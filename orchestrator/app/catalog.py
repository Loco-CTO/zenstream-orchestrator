from __future__ import annotations

import contextvars
import hashlib
import json
import math
import threading
import time
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import UUID

from app import deezer_artwork, utaite_artwork
from app.config import Config
from app.images import LocalArtworkCache
from app.local_metadata import LOCAL_ARTWORK_NAMES, local_artwork_type
from app.logging_config import get_logger
from app.metadata_domain import (
    clean_music_title,
    fallback_tiers,
    is_language_code_placeholder,
    locale_variants,
)
from app.metadata_services import (
    CATALOG_ITEM_PROJECTION_SCHEMA,
    MUSIC_ENTITY_TYPES,
    MetadataReadService,
    _has_lastfm_boilerplate,
    _sanitize_lastfm_payload,
    merge_music_projection_fallback,
)
from app.models.artist_artwork import ArtistArtworkSettings
from app.models.metadata import (
    MetadataLanguageSettings,
    iso_now,
    normalize_metadata_locale,
)
from app.providers import IMAGE_TYPES, PRIMARY_PROVIDER_BY_ENTITY
from app.search_scoring import (
    CATALOG_FILTER_YEAR_FIELDS,
    catalog_filter_year,
    catalog_label_key,
    match_score,
    normalize_search_text,
    trigram_set,
)
from fastapi import HTTPException

logger = get_logger("catalog")

SEARCH_ENTITY_TYPES = ("movie", "series", "collection", "release", "artist", "track")
HOME_RECOMMENDATION_HISTORY_LIMIT = 100
HOME_RECOMMENDATION_ACTIVITY_SAMPLE_LIMIT = 500
HOME_RECOMMENDATION_GENRE_LIMIT = 6
HOME_RECOMMENDATION_CANDIDATES_PER_GENRE = 48
HOME_RECOMMENDATION_RESULT_LIMIT = 18
HOME_USER_STATE_SAMPLE_LIMIT = 500
HOME_CONTINUE_STATE_SAMPLE_LIMIT = 500
HOME_NEXT_UP_STATE_SAMPLE_LIMIT = 5000
HOME_NEXT_UP_SEASON_LIMIT = 32
HOME_NEXT_UP_EPISODE_SCAN_LIMIT = 128
HOME_DEGRADED_CANDIDATE_LIMIT = 500
HOME_RECENT_FILE_SAMPLE_LIMIT = 4096
HOME_NEWLY_ADDED_SERIES_LIMIT = 18
HOME_NEWLY_ADDED_BATCH_WINDOW_NS = 3_600_000_000_000
HOME_STATE_RELATIONSHIP_SCAN_LIMIT = 2000
HOME_DISCOVERY_CANDIDATE_LIMIT = 36


def _search_facets(counts: dict[str, int] | None = None) -> dict[str, int]:
    values = counts or {}
    facets = {
        entity_type: int(values.get(entity_type, 0))
        for entity_type in SEARCH_ENTITY_TYPES
    }
    facets["all"] = sum(facets.values())
    return {"all": facets.pop("all"), **facets}


def _empty_search_page(page: int, page_size: int) -> dict:
    return {
        "items": [],
        "page": page,
        "pageSize": page_size,
        "total": 0,
        "facets": _search_facets(),
    }


def _catalog_filter_keys(
    genres: list[str] | None,
    official_ratings: list[str] | None,
) -> tuple[list[str], list[str]]:
    genre_keys = sorted(
        {
            normalize_search_text(value)
            for value in (genres or [])
            if isinstance(value, str) and value.strip()
        }
    )
    rating_keys = sorted(
        {
            catalog_label_key(value)
            for value in (official_ratings or [])
            if isinstance(value, str) and value.strip()
        }
    )
    if len(genre_keys) > 20 or len(rating_keys) > 20:
        raise HTTPException(400, "Too many catalog filters.")
    return genre_keys, rating_keys


def _catalog_named_filter_keys(values: list[str] | None) -> list[str]:
    keys = sorted(
        {
            catalog_label_key(value)
            for value in (values or [])
            if isinstance(value, str) and value.strip()
        }
    )
    if len(keys) > 20:
        raise HTTPException(400, "Too many catalog filters.")
    return keys


def _catalog_year_range(
    year_from: int | None,
    year_to: int | None,
) -> tuple[int | None, int | None]:
    if year_from is not None and year_to is not None and year_from > year_to:
        return year_to, year_from
    return year_from, year_to


def _catalog_watch_state(value: str | None) -> str | None:
    normalized = value.strip().casefold() if isinstance(value, str) else ""
    if not normalized:
        return None
    if normalized not in {"watched", "unwatched"}:
        raise HTTPException(400, "watchState must be watched or unwatched.")
    return normalized


def _catalog_metadata_matches(
    metadata: dict,
    genre_keys: list[str],
    rating_keys: list[str],
    *,
    year_from: int | None = None,
    year_to: int | None = None,
    watch_state: str | None = None,
    favorites_only: bool = False,
    user_state: dict | None = None,
    artist_keys: list[str] | None = None,
    album_artist_keys: list[str] | None = None,
    album_type_keys: list[str] | None = None,
) -> bool:
    if genre_keys:
        values = metadata.get("genres") or metadata.get("tags") or []
        item_genres = {
            normalize_search_text(value)
            for value in values
            if isinstance(value, str) and value.strip()
        }
        if not item_genres.intersection(genre_keys):
            return False
    if rating_keys:
        rating = catalog_label_key(metadata.get("officialRating"))
        if rating not in rating_keys:
            return False
    if year_from is not None or year_to is not None:
        item_year = catalog_filter_year(
            *(metadata.get(field) for field in CATALOG_FILTER_YEAR_FIELDS)
        )
        if item_year is None:
            return False
        if year_from is not None and item_year < year_from:
            return False
        if year_to is not None and item_year > year_to:
            return False
    state = user_state or {}
    if favorites_only and not state.get("favorite"):
        return False
    if watch_state == "watched" and not state.get("played"):
        return False
    if watch_state == "unwatched" and state.get("played"):
        return False
    if artist_keys:
        artist_names = set()
        for field in ("artists", "contributingArtists"):
            values = metadata.get(field) or []
            if not isinstance(values, list):
                values = [values]
            for value in values:
                name = value.get("name") if isinstance(value, dict) else value
                if isinstance(name, str) and name.strip():
                    artist_names.add(catalog_label_key(name))
        album_artist = metadata.get("albumArtist")
        if isinstance(album_artist, str) and album_artist.strip():
            artist_names.add(catalog_label_key(album_artist))
        if not artist_names.intersection(artist_keys):
            return False
    if album_artist_keys:
        album_artist = catalog_label_key(metadata.get("albumArtist"))
        if album_artist not in album_artist_keys:
            return False
    if album_type_keys:
        album_types = set()
        for field in ("albumType", "albumSecondaryTypes"):
            values = metadata.get(field) or []
            if isinstance(values, str):
                values = [values]
            if isinstance(values, list):
                album_types.update(
                    catalog_label_key(value)
                    for value in values
                    if isinstance(value, str) and value.strip()
                )
        if not album_types.intersection(album_type_keys):
            return False
    return True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _date_from_ns(value: int | None) -> str:
    return (
        datetime.fromtimestamp(value / 1_000_000_000, tz=timezone.utc).isoformat()
        if value is not None
        else ""
    )


def _sanitize_projected_lastfm(value: dict) -> dict:
    namespaces = value.get("providers")
    has_lastfm_namespace = isinstance(namespaces, dict) and isinstance(
        namespaces.get("lastfm"), dict
    )
    has_legacy_text = any(
        _has_lastfm_boilerplate(value.get(field))
        for field in ("overview", "description")
    )
    if not has_lastfm_namespace and not has_legacy_text:
        return value
    return _sanitize_lastfm_payload(value)


def _has_projected_artwork(value: dict) -> bool:
    images = value.get("images")
    return isinstance(images, dict) and any(
        isinstance(image, dict) and image.get("url") for image in images.values()
    )


class _CatalogDatabase:
    def __init__(self, database):
        self._database = database

    def execute(self, query, params=None):
        context = Catalog._read_context.get() if "Catalog" in globals() else None
        if context is not None:
            context.query_count += 1
        statement = str(query or "").lstrip().upper()
        if statement.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
            return self._database.execute(query, params)
        return self._database.read_execute(query, params)

    def transaction(self):
        return self._database.transaction()

    def __getattr__(self, name):
        return getattr(self._database, name)


class _CatalogReadContext:
    def __init__(self, catalog, user_id: str):
        self.catalog = catalog
        self.user_id = user_id
        self.entity_rows: dict[str, tuple | None] = {}
        self.provider_ids: dict[str, list[dict]] = {}
        self.artist_follow_identities: dict[str, dict | None] = {}
        self.graph: tuple[dict, dict, dict] | None = None
        self.relationship_roots: set[str] = set()
        self.relationship_entities: dict[str, tuple[str | None, str]] = {}
        self.relationship_children: dict[str, list[str]] = {}
        self.incomplete_relationship_roots: set[str] = set()
        self.direct_states: dict[str, tuple | None] | None = None
        self.projected_states: dict[str, tuple] = {}
        self.empty_state_counts: dict[str, int] = {}
        self.projected_metadata: dict[tuple[str, str], dict] = {}
        self.metadata_results: dict[tuple[str, str], dict] = {}
        self.projected_metadata_loaded: set[tuple[str, str]] = set()
        self.playable_descendants: dict[str, list[str]] = {}
        self.resolved_states: dict[str, dict] = {}
        self.following_states: dict[str, bool] = {}
        self.series_primary_images: dict[tuple[str, str], dict | None] = {}
        self.series_metadata: dict[tuple[str, str], dict | None] = {}
        self.audio_fields: dict[str, tuple[int | None, int | None, float]] = {}
        self.music_artist_links: dict[
            str, tuple[dict[str, str], dict[str, str | None]]
        ] = {}
        self.collection_year_ranges: dict[tuple[str, str], str | None] = {}
        self.collection_year_ranges_loaded: set[str] = set()
        self.metadata_service = MetadataReadService(catalog.db)
        self.configured_languages: list[str] | None = None
        self.allowed_library_ids: set[str] | None = None
        self.table_presence: dict[str, bool] = {}
        self.timings: dict[str, float] = {}
        self.date_values: dict[
            tuple[frozenset[str], frozenset[str] | None], dict[str, dict[str, str]]
        ] = {}
        self.date_root_values: dict[tuple[frozenset[str], str], dict[str, str]] = {}
        self.date_requested_roots = 0
        self.date_rollup_hits = 0
        self.date_fallback_roots = 0
        self.date_scan_states: set[str] = set()
        self.selected_rows = 0
        self.query_count = 0
        self.read_model_ready: bool | None = None
        self.table_columns: dict[str, set[str]] = {}
        self.search_mode: str | None = None
        self.search_query_chars: int | None = None
        self.search_gram_count: int | None = None
        self.search_match_count: int | None = None
        self.search_page_rows: int | None = None

    def measure(self, stage: str, action):
        started = time.perf_counter()
        try:
            return action()
        finally:
            self.timings[stage] = self.timings.get(stage, 0.0) + (
                time.perf_counter() - started
            )


def _catalog_read(method):
    @wraps(method)
    def wrapped(self, user_id: str, *args, **kwargs):
        active = self._read_context.get()
        if active is not None and active.user_id == user_id:
            return method(self, user_id, *args, **kwargs)
        context = _CatalogReadContext(self, user_id)
        token = self._read_context.set(context)
        started = time.perf_counter()
        try:
            with self.db.read_session(label=f"catalog:{method.__name__}"):
                return method(self, user_id, *args, **kwargs)
        finally:
            elapsed = time.perf_counter() - started
            details = " ".join(
                f"{stage}_seconds={duration:.3f}"
                for stage, duration in sorted(context.timings.items())
            )
            if context.date_requested_roots:
                details = " ".join(
                    part
                    for part in (
                        details,
                        f"date_requested_roots={context.date_requested_roots}",
                        f"date_rollup_hits={context.date_rollup_hits}",
                        f"date_fallback_roots={context.date_fallback_roots}",
                        "date_scan_states="
                        + ",".join(sorted(context.date_scan_states)),
                    )
                    if part
                )
            if context is not None:
                details = " ".join(
                    part
                    for part in (
                        details,
                        f"selected_rows={context.selected_rows}",
                        f"query_count={context.query_count}",
                    )
                    if part
                )
                if method.__name__ == "search":
                    details = " ".join(
                        part
                        for part in (
                            details,
                            f"search_mode={context.search_mode or 'unknown'}",
                            f"search_query_chars={context.search_query_chars or 0}",
                            f"search_gram_count={context.search_gram_count or 0}",
                            f"search_match_count={context.search_match_count or 0}",
                            f"search_page_rows={context.search_page_rows or 0}",
                        )
                        if part
                    )
            log = logger.warning if elapsed > 2 else logger.debug
            log(
                "catalog request complete operation=%s user_id=%s duration_seconds=%.3f %s",
                method.__name__,
                user_id,
                elapsed,
                details,
            )
            self._read_context.reset(token)

    return wrapped


class Catalog:
    _read_context: contextvars.ContextVar[_CatalogReadContext | None] = (
        contextvars.ContextVar("catalog_read_context", default=None)
    )

    def __init__(self):
        self.db = _CatalogDatabase(Config().database)
        self._home_cache_lock = threading.Lock()
        self._home_cache: dict[tuple, tuple[float, dict]] = {}
        self._home_inflight: dict[tuple, threading.Event] = {}
        self._home_cache_epoch = 0
        self._home_user_epochs: dict[str, int] = {}

    def _invalidate_home_cache(self, user_id: str | None = None) -> None:
        lock = getattr(self, "_home_cache_lock", None)
        if lock is None:
            return
        with lock:
            if user_id is None:
                self._home_cache_epoch = getattr(self, "_home_cache_epoch", 0) + 1
                self._home_cache.clear()
            else:
                if not hasattr(self, "_home_user_epochs"):
                    self._home_user_epochs = {}
                self._home_user_epochs[user_id] = (
                    self._home_user_epochs.get(user_id, 0) + 1
                )
                if len(self._home_user_epochs) > 4096:
                    for stale_user in list(self._home_user_epochs)[:2048]:
                        if stale_user != user_id:
                            self._home_user_epochs.pop(stale_user, None)
                self._home_cache = {
                    key: value
                    for key, value in self._home_cache.items()
                    if key[0] != user_id
                }

    def _watch_history_enabled(self, user_id: str) -> bool:
        if not self._has_table("account_preferences"):
            return True
        rows = self.db.execute(
            "SELECT watch_history_enabled FROM account_preferences WHERE user_id=?",
            (user_id,),
        )
        return not rows or bool(rows[0][0])

    def _context(self, user_id: str) -> _CatalogReadContext | None:
        context = self._read_context.get()
        return context if context and context.user_id == user_id else None

    def _configured_languages(self, user_id: str) -> list[str]:
        context = self._context(user_id)
        if context is None:
            return MetadataLanguageSettings().get()
        if context.configured_languages is None:
            context.configured_languages = MetadataLanguageSettings().get()
        return context.configured_languages

    def allowed_libraries(self, user_id: str) -> set[str]:
        context = self._context(user_id)
        if context and context.allowed_library_ids is not None:
            return set(context.allowed_library_ids)
        values = {
            row[0]
            for row in self.db.execute(
                "SELECT library_id FROM user_library_access WHERE user_id=?",
                (user_id,),
            )
        }
        if context:
            context.allowed_library_ids = set(values)
        return values

    def _table_exists(self, name: str) -> bool:
        context = self._read_context.get()
        if context and name in context.table_presence:
            return context.table_presence[name]
        value = bool(
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            )
        )
        if context:
            context.table_presence[name] = value
        return value

    def _has_table(self, name: str) -> bool:
        return self._table_exists(name)

    def _table_columns(self, name: str) -> set[str]:
        context = self._read_context.get()
        if context and name in context.table_columns:
            return context.table_columns[name]
        columns = {value[1] for value in self.db.execute(f"PRAGMA table_info({name})")}
        if context:
            context.table_columns[name] = columns
        return columns

    def _library_sort_order_sql(self, alias: str | None = None) -> str:
        """Use the persisted order when available, with a legacy-schema fallback."""
        cache_name = "_library_has_sort_order"
        if not hasattr(self, cache_name):
            columns = {
                row[1] for row in self.db.execute("PRAGMA table_info(libraries)")
            }
            setattr(self, cache_name, "sort_order" in columns)
        column = f"{alias}.sort_order" if alias else "sort_order"
        return column if getattr(self, cache_name) else "0"

    def _read_model_ready(self) -> bool:
        context = self._read_context.get()
        if context and context.read_model_ready is not None:
            return context.read_model_ready
        tracked = {
            "catalog_entity_summary",
            "catalog_item_projection",
            "catalog_read_model_status",
            "catalog_user_summary",
            "catalog_item_genres",
            "catalog_library_summary",
            "catalog_root_search_grams",
            "catalog_artwork_selection",
            "entity_person_credits",
            "entity_provider_ids",
        }
        placeholders = ",".join("?" for _ in tracked)
        present = {
            row[0]
            for row in self.db.execute(
                f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
                sorted(tracked),
            )
        }
        if context:
            context.table_presence.update({name: name in present for name in tracked})
        if not {
            "catalog_entity_summary",
            "catalog_item_projection",
            "catalog_read_model_status",
        }.issubset(present):
            value = False
            if context:
                context.read_model_ready = value
            return value
        rows = self.db.execute("SELECT state FROM catalog_read_model_status WHERE id=1")
        value = bool(rows and rows[0][0] == "ready")
        if context:
            context.read_model_ready = value
        return value

    def _library_supports_last_added(self, library_ids: set[str]) -> set[str]:
        if not library_ids:
            return set()
        if self._has_table("catalog_library_summary"):
            placeholders = ",".join("?" for _ in library_ids)
            return {
                row[0]
                for row in self.db.execute(
                    f"SELECT library_id FROM catalog_library_summary WHERE supports_last_added=1 AND library_id IN ({placeholders})",
                    sorted(library_ids),
                )
            }
        placeholders = ",".join("?" for _ in library_ids)
        supported = {
            row[0]
            for row in self.db.execute(
                "SELECT l.id FROM libraries l "
                f"WHERE l.id IN ({placeholders}) AND EXISTS ("
                "SELECT 1 FROM library_entities child "
                "WHERE child.library_id=l.id AND child.parent_id IS NOT NULL LIMIT 1)",
                sorted(library_ids),
            )
        }
        if self._has_table("collection_members"):
            supported.update(
                row[0]
                for row in self.db.execute(
                    "SELECT DISTINCT parent.library_id "
                    "FROM collection_members member "
                    "JOIN library_entities parent ON parent.id=member.collection_entity_id "
                    f"WHERE parent.library_id IN ({placeholders})",
                    sorted(library_ids),
                )
            )
        return supported

    def require_library(self, user_id: str, library_id: str) -> dict:
        if library_id not in self.allowed_libraries(user_id):
            raise HTTPException(404, "Library not found.")
        sort_order = self._library_sort_order_sql()
        rows = self.db.execute(
            f"SELECT id,name,type,{sort_order} AS sort_order,scan_state,last_scan_finished_at FROM libraries WHERE id=?",
            (library_id,),
        )
        if not rows:
            raise HTTPException(404, "Library not found.")
        row = rows[0]
        generation_table = (
            "catalog_library_summary"
            if self._has_table("catalog_library_summary")
            else (
                "catalog_projection_status"
                if self._has_table("catalog_projection_status")
                else None
            )
        )
        generation = (
            self.db.execute(
                f"SELECT generation FROM {generation_table} WHERE library_id=?",
                (library_id,),
            )
            if generation_table
            else []
        )
        context = self._context(user_id)
        supported = (
            context.measure(
                "library_capabilities",
                lambda: self._library_supports_last_added({library_id}),
            )
            if context
            else self._library_supports_last_added({library_id})
        )
        return {
            "id": row[0],
            "name": row[1],
            "type": row[2],
            "sortOrder": int(row[3] or 0),
            "scanState": row[4],
            "lastScanFinishedAt": row[5],
            "supportsLastAdded": library_id in supported,
            "catalogGeneration": int(generation[0][0]) if generation else 0,
        }

    def _supports_last_added(self, library_id: str) -> bool:
        return bool(
            self.db.execute(
                "SELECT 1 FROM library_entities child JOIN library_entities parent ON parent.id=child.parent_id WHERE parent.library_id=? LIMIT 1",
                (library_id,),
            )
            or (
                self._has_table("collection_members")
                and self.db.execute(
                    "SELECT 1 FROM collection_members m JOIN library_entities parent ON parent.id=m.collection_entity_id WHERE parent.library_id=? LIMIT 1",
                    (library_id,),
                )
            )
        )

    def libraries(self, user_id: str) -> list[dict]:
        allowed = self.allowed_libraries(user_id)
        if not allowed:
            return []
        sort_order = self._library_sort_order_sql()
        rows = self.db.execute(
            f"SELECT id,name,type,{sort_order} AS sort_order,scan_state,last_scan_finished_at FROM libraries WHERE id IN ({','.join('?' for _ in allowed)}) AND type IN ('movies','tv_series','music','collection') ORDER BY COALESCE({sort_order},0) DESC,name COLLATE NOCASE,id",
            list(allowed),
        )
        context = self._context(user_id)
        supported = (
            context.measure(
                "library_capabilities",
                lambda: self._library_supports_last_added({row[0] for row in rows}),
            )
            if context
            else self._library_supports_last_added({row[0] for row in rows})
        )
        generations = {}
        generation_table = (
            "catalog_library_summary"
            if self._has_table("catalog_library_summary")
            else (
                "catalog_projection_status"
                if self._has_table("catalog_projection_status")
                else None
            )
        )
        if rows and generation_table:
            generations = {
                row[0]: int(row[1])
                for row in self.db.execute(
                    f"SELECT library_id,generation FROM {generation_table} WHERE library_id IN ({','.join('?' for _ in rows)})",
                    [row[0] for row in rows],
                )
            }
        return [
            {
                "id": row[0],
                "name": row[1],
                "type": row[2],
                "sortOrder": int(row[3] or 0),
                "scanState": row[4],
                "lastScanFinishedAt": row[5],
                "supportsLastAdded": row[0] in supported,
                "catalogGeneration": generations.get(row[0], 0),
            }
            for row in rows
        ]

    def _entity_row(self, entity_id: str):
        context = self._read_context.get()
        if context is not None and entity_id in context.entity_rows:
            return context.entity_rows[entity_id]
        rows = self.db.execute(
            "SELECT id,library_id,parent_id,entity_type,relative_path,season_number,episode_number,episode_end_number,created_at,updated_at FROM library_entities WHERE id=?",
            (entity_id,),
        )
        row = rows[0] if rows else None
        if context is not None:
            context.entity_rows[entity_id] = row
        return row

    def _audio_fields(self, entity_id: str) -> tuple[int | None, int | None, float]:
        """Return catalog-owned track numbers and the probed duration.

        Track numbers live on the entity while duration is authoritative in the
        media source table.  Keep this read tolerant of older/minimal schemas so
        catalog reads remain usable while a read-model migration is in flight.
        """
        context = self._read_context.get()
        if context is not None and entity_id in context.audio_fields:
            return context.audio_fields[entity_id]
        disc_number: int | None = None
        track_number: int | None = None
        duration = 0.0
        try:
            rows = self.db.execute(
                "SELECT disc_number,track_number FROM library_entities WHERE id=?",
                (entity_id,),
            )
            if rows:
                disc_number = rows[0][0]
                track_number = rows[0][1]
        except Exception:
            # A few legacy test/embedded schemas do not carry the optional
            # music ordering columns yet.
            pass
        if self._has_table("media_sources"):
            try:
                rows = self.db.execute(
                    "SELECT MAX(COALESCE(duration_seconds,0)) FROM media_sources WHERE entity_id=?",
                    (entity_id,),
                )
                if rows and rows[0][0] is not None:
                    duration = max(0.0, float(rows[0][0] or 0))
            except (TypeError, ValueError):
                duration = 0.0
        value = (disc_number, track_number, duration)
        if context is not None:
            context.audio_fields[entity_id] = value
        return value

    def require_entity(self, user_id: str, entity_id: str):
        row = self._entity_row(entity_id)
        if not row or row[1] not in self.allowed_libraries(user_id):
            raise HTTPException(404, "Item not found.")
        return row

    def _preload_provider_ids(self, entity_ids: list[str]) -> None:
        context = self._read_context.get()
        if context is None:
            return
        missing = list(
            dict.fromkeys(
                entity_id
                for entity_id in entity_ids
                if entity_id not in context.provider_ids
            )
        )
        if not missing:
            return
        if not self._has_table("entity_provider_ids"):
            context.provider_ids.update({entity_id: [] for entity_id in missing})
            return
        placeholders = ",".join("?" for _ in missing)
        rows = self.db.execute(
            "SELECT entity_id,provider,identifier_type,provider_id "
            f"FROM entity_provider_ids WHERE entity_id IN ({placeholders}) "
            "ORDER BY entity_id,provider",
            missing,
        )
        grouped = {entity_id: [] for entity_id in missing}
        for entity_id, provider, identifier_type, provider_id in rows:
            grouped[entity_id].append(
                {"provider": provider, "type": identifier_type, "id": provider_id}
            )
        for entity_id, values in grouped.items():
            entity_row = context.entity_rows.get(entity_id)
            entity_type = entity_row[3] if entity_row else None
            primary = PRIMARY_PROVIDER_BY_ENTITY.get(entity_type)
            values.sort(
                key=lambda value: (
                    0 if primary and value["provider"] == primary else 1,
                    value["provider"],
                )
            )
        context.provider_ids.update(grouped)

    def _provider_ids(self, entity_id: str, entity_type: str) -> list[dict]:
        context = self._read_context.get()
        if context is not None and entity_id in context.provider_ids:
            return context.provider_ids[entity_id]
        if not self._has_table("entity_provider_ids"):
            if context is not None:
                context.provider_ids[entity_id] = []
            return []
        primary = PRIMARY_PROVIDER_BY_ENTITY.get(entity_type)
        rows = self.db.execute(
            "SELECT provider,identifier_type,provider_id FROM entity_provider_ids WHERE entity_id=? ORDER BY CASE WHEN provider=? THEN 0 ELSE 1 END,provider",
            (entity_id, primary),
        )
        values = [{"provider": row[0], "type": row[1], "id": row[2]} for row in rows]
        if context is not None:
            context.provider_ids[entity_id] = values
        return values

    def _artist_follow_identity_batch(
        self, user_id: str, entity_ids: list[str]
    ) -> dict[str, dict | None]:
        observations: dict[str, dict | None] = dict.fromkeys(entity_ids)
        if (
            not entity_ids
            or not self._has_table("entity_provider_ids")
            or not self._has_table("account_sync_fields")
        ):
            return observations
        for offset in range(0, len(entity_ids), 400):
            ids = entity_ids[offset : offset + 400]
            params = ",".join("?" for _ in ids)
            rows = self.db.execute(
                "SELECT e.id,p.provider_id,COALESCE(sync.revision,0) "
                "FROM library_entities e JOIN entity_provider_ids p ON p.entity_id=e.id "
                "JOIN user_library_access access ON access.library_id=e.library_id AND access.user_id=? "
                "LEFT JOIN account_sync_fields sync ON sync.user_id=access.user_id "
                "AND sync.target_id=e.id AND sync.field='following' "
                f"WHERE e.id IN ({params}) AND e.entity_type='artist' "
                "AND p.provider='musicbrainz' AND p.identifier_type='artist' AND NOT EXISTS ("
                "SELECT 1 FROM entity_provider_ids other "
                "JOIN library_entities duplicate ON duplicate.id=other.entity_id "
                "WHERE other.provider=p.provider AND other.provider_id=p.provider_id "
                "AND other.identifier_type=p.identifier_type AND duplicate.library_id=e.library_id "
                "AND duplicate.entity_type='artist' AND duplicate.id<>e.id)",
                [user_id, *ids],
            )
            for entity_id, mbid, version in rows:
                try:
                    canonical = isinstance(mbid, str) and str(UUID(mbid)) == mbid
                except ValueError:
                    canonical = False
                if canonical:
                    observations[entity_id] = {
                        "musicBrainzId": mbid,
                        "followingRevision": version,
                    }
        return observations

    def _artist_follow_identity(self, user_id: str, artist_id: str) -> dict | None:
        context = self._context(user_id)
        if context and artist_id in context.artist_follow_identities:
            return context.artist_follow_identities[artist_id]
        observations = self._artist_follow_identity_batch(user_id, [artist_id])
        if context:
            context.artist_follow_identities.update(observations)
        return observations[artist_id]

    @staticmethod
    def _consistent_artist_presentation(metadata: dict, mbid: str) -> bool:
        # Metadata may come from an older localized/provider projection.
        # It never supplies the observation, but a conflicting known identity
        # makes the displayed snapshot unsuitable for guarded follows.
        if metadata.get("provider") == "musicbrainz" and metadata.get(
            "providerId"
        ) not in (None, "", mbid):
            return False
        identities = metadata.get("ids")
        return not isinstance(identities, list) or not any(
            isinstance(identity, dict)
            and identity.get("provider") == "musicbrainz"
            and identity.get("identifierType", identity.get("type")) == "artist"
            and identity.get("id") not in (None, "", mbid)
            for identity in identities
        )

    def _read_service(self) -> MetadataReadService:
        context = self._read_context.get()
        return (
            context.metadata_service
            if context is not None
            else MetadataReadService(self.db)
        )

    def _hydrate_projected_metadata(
        self,
        entity_id: str,
        entity_type: str,
        language: str,
        projected: dict,
    ) -> dict:
        value = _sanitize_projected_lastfm(projected)
        provider_ids = self._provider_ids(entity_id, entity_type)
        reader = self._read_service()
        if entity_type in MUSIC_ENTITY_TYPES:
            projection_has_artwork = _has_projected_artwork(value)
            resolve = lambda: reader.resolve_public(
                entity_id, entity_type, provider_ids, language
            )
            context = self._read_context.get()
            resolved = context.measure("metadata", resolve) if context else resolve()
            resolved_metadata = resolved.get("metadata") or {}
            value, changed = merge_music_projection_fallback(value, resolved_metadata)
            resolved_images = resolved_metadata.get("images")
            if isinstance(resolved_images, dict) and resolved_images:
                if value.get("images") != resolved_images:
                    changed = True
                value["images"] = resolved_images
            reader.schedule_music_cache_repair(
                entity_id,
                entity_type,
                provider_ids,
                projection_changed=changed,
                projection_has_artwork=projection_has_artwork,
            )
            return value

        if not _has_projected_artwork(value):
            if provider_ids:
                # A projection can be published before an eager artwork
                # materialization finishes. Resolve the ready cache directly
                # instead of returning a stale empty image map.
                resolved_artwork = reader.resolve_public(
                    entity_id, entity_type, provider_ids, language
                )
                resolved_images = resolved_artwork["metadata"].get("images")
                if isinstance(resolved_images, dict) and resolved_images:
                    value["images"] = resolved_images
        return value

    @_catalog_read
    def metadata(
        self, user_id: str, entity_id: str, language: str, include_credits: bool = False
    ) -> dict:
        row = self.require_entity(user_id, entity_id)
        configured = self._configured_languages(user_id)
        language = normalize_metadata_locale(language)
        if language not in configured:
            raise HTTPException(400, "Metadata language is not configured.")
        context = self._context(user_id)
        metadata_cache_key = (entity_id, language)
        if context and not include_credits:
            cached = context.metadata_results.get(metadata_cache_key)
            if cached is not None:
                return cached
        projection_loaded = bool(
            context and (entity_id, language) in context.projected_metadata_loaded
        )
        projected = (
            context.projected_metadata.get((entity_id, language)) if context else None
        )
        if (
            isinstance(projected, dict)
            and isinstance(projected.get("images"), dict)
            and projected.get("_catalogItemProjectionSchema")
            == CATALOG_ITEM_PROJECTION_SCHEMA
            and not any(
                is_language_code_placeholder(projected.get(field))
                for field in ("overview", "description")
            )
        ):
            value = self._hydrate_projected_metadata(
                entity_id, row[3], language, dict(projected)
            )
            value = self._merge_local_artwork(entity_id, language, value)
            if context:
                context.projected_metadata[(entity_id, language)] = value
            if include_credits:
                value = dict(value)
                value["credits"] = self.credits(
                    user_id, entity_id, language, value.get("originalLanguage")
                )
            result = {"metadata": value}
            if context and not include_credits:
                context.metadata_results[metadata_cache_key] = result
            return result
        projection_table = (
            "catalog_item_projection"
            if self._read_model_ready() and self._has_table("catalog_item_projection")
            else (
                "catalog_metadata_projection"
                if self._has_table("catalog_metadata_projection")
                else None
            )
        )
        if projection_table and not projection_loaded:
            rows = self.db.execute(
                f"SELECT payload FROM {projection_table} WHERE entity_id=? AND locale=?",
                (entity_id, language),
            )
            if context:
                context.projected_metadata_loaded.add((entity_id, language))
            if rows:
                try:
                    value = json.loads(rows[0][0])
                    if (
                        isinstance(value, dict)
                        and isinstance(value.get("images"), dict)
                        and value.get("_catalogItemProjectionSchema")
                        == CATALOG_ITEM_PROJECTION_SCHEMA
                        and not any(
                            is_language_code_placeholder(value.get(field))
                            for field in ("overview", "description")
                        )
                    ):
                        resolved_value = self._hydrate_projected_metadata(
                            entity_id, row[3], language, dict(value)
                        )
                        resolved_value = self._merge_local_artwork(
                            entity_id, language, resolved_value
                        )
                        if context:
                            context.projected_metadata[(entity_id, language)] = (
                                resolved_value
                            )
                        if include_credits:
                            resolved_value = dict(resolved_value)
                            resolved_value["credits"] = self.credits(
                                user_id,
                                entity_id,
                                language,
                                resolved_value.get("originalLanguage"),
                            )
                        result = {"metadata": resolved_value}
                        if context and not include_credits:
                            context.metadata_results[metadata_cache_key] = result
                        return result
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
        resolve = lambda: self._read_service().resolve_public(
            entity_id, row[3], self._provider_ids(entity_id, row[3]), language
        )
        resolved = context.measure("metadata", resolve) if context else resolve()
        resolved["metadata"] = self._merge_local_artwork(
            entity_id, language, resolved["metadata"]
        )
        if include_credits:
            resolved["metadata"] = dict(resolved["metadata"])
            resolved["metadata"]["credits"] = self.credits(
                user_id,
                entity_id,
                language,
                resolved["metadata"].get("originalLanguage"),
            )
        elif context:
            context.metadata_results[metadata_cache_key] = resolved
        return resolved

    def credits(
        self,
        user_id: str,
        entity_id: str,
        language: str,
        original_language: str | None = None,
    ) -> dict[str, list[dict]]:
        self.require_entity(user_id, entity_id)
        if not self._has_table("entity_person_credits"):
            return {"cast": [], "crew": []}
        available = {
            row[0]
            for row in self.db.execute(
                "SELECT DISTINCT locale FROM entity_person_credits WHERE entity_id=?",
                (entity_id,),
            )
        }
        configured = MetadataLanguageSettings().get()
        tiers = fallback_tiers(
            language, original_language, media=False, include_english="en" in configured
        )
        locale_order: list[str] = []
        for tier in tiers:
            for variant in locale_variants(tier, available):
                if variant not in locale_order:
                    locale_order.append(variant)
        if not locale_order:
            return {"cast": [], "crew": []}
        localization_name = "''"
        localization_join = ""
        if self._has_table("person_localizations"):
            localization_join = "LEFT JOIN person_localizations l ON l.person_id=c.person_id AND l.locale=c.locale "
            localization_columns = {
                row[1]
                for row in self.db.execute("PRAGMA table_info(person_localizations)")
            }
            if "name" in localization_columns:
                localization_name = "l.name"
            elif "localized_name" in localization_columns:
                localization_name = "l.localized_name"
            elif "value" in localization_columns:
                localization_name = "l.value"
        rank_sql = (
            "CASE c.locale "
            + " ".join("WHEN ? THEN ?" for _ in locale_order)
            + " ELSE 999 END"
        )
        rank_params: list[object] = []
        for index, locale in enumerate(locale_order):
            rank_params.extend([locale, index])
        rows = self.db.execute(
            "WITH ranked AS ("
            "SELECT c.person_id,c.credit_type,COALESCE("
            + localization_name
            + ", '') AS name,c.role,c.department,c.credit_order,p.local_path,p.image_blur_hash,p.updated_at,c.id,"
            f"DENSE_RANK() OVER (PARTITION BY c.credit_type ORDER BY {rank_sql}) AS locale_rank "
            "FROM entity_person_credits c JOIN people p ON p.id=c.person_id "
            + localization_join
            + "WHERE c.entity_id=? AND c.locale IN ("
            + ",".join("?" for _ in locale_order)
            + ")"
            ") SELECT person_id,credit_type,name,role,department,credit_order,local_path,image_blur_hash,updated_at "
            "FROM ranked WHERE locale_rank=1 ORDER BY credit_type,credit_order,id",
            [*rank_params, entity_id, *locale_order],
        )
        result = {"cast": [], "crew": []}
        for (
            person_id,
            credit_type,
            name,
            role,
            department,
            order,
            local_path,
            blur_hash,
            updated_at,
        ) in rows:
            value = {"id": person_id, "name": name, "order": order}
            if credit_type == "cast":
                value["character"] = role
            else:
                value["job"] = role
                value["department"] = department
            if local_path:
                version = hashlib.sha256(
                    f"{local_path}:{updated_at or ''}".encode()
                ).hexdigest()[:12]
                value["image"] = {
                    "url": f"/api/catalog/items/{entity_id}/people/{person_id}/image?v={version}"
                }
                if blur_hash:
                    value["image"]["blurHash"] = blur_hash
            result[credit_type].append(value)
        return result

    def person_image_source(
        self, user_id: str, entity_id: str, person_id: str
    ) -> tuple[Path, str] | None:
        if not self._has_table("entity_person_credits"):
            return None
        rows = self.db.execute(
            "SELECT p.local_path,p.updated_at FROM entity_person_credits c "
            "JOIN people p ON p.id=c.person_id "
            "JOIN library_entities e ON e.id=c.entity_id "
            "JOIN user_library_access a ON a.library_id=e.library_id AND a.user_id=? "
            "WHERE c.entity_id=? AND c.person_id=? AND p.local_path IS NOT NULL LIMIT 1",
            (user_id, entity_id, person_id),
        )
        if not rows or not rows[0][0]:
            return None
        path = Path(rows[0][0])
        if not path.is_file():
            return None
        version = hashlib.sha256(f"{path}:{rows[0][1] or ''}".encode()).hexdigest()[:12]
        return path, version

    def person_image(self, user_id: str, entity_id: str, person_id: str) -> Path | None:
        source = self.person_image_source(user_id, entity_id, person_id)
        return source[0] if source else None

    def local_artwork(
        self, entity_id: str, image_type: str
    ) -> tuple[Path, str | None] | None:
        row = self._entity_row(entity_id)
        if not row or image_type not in LOCAL_ARTWORK_NAMES:
            return None
        library_columns = self._table_columns("libraries")
        if "directory" not in library_columns:
            return None
        directory_rows = self.db.execute(
            "SELECT directory FROM libraries WHERE id=?", (row[1],)
        )
        if not directory_rows or not directory_rows[0][0]:
            return None
        columns = self._table_columns("media_files")
        if not columns or "quick_fingerprint" not in columns:
            return None
        blur_field = ",image_blur_hash" if "image_blur_hash" in columns else ""
        cache = LocalArtworkCache(self.db)
        for values in self.db.execute(
            f"SELECT relative_path,quick_fingerprint{blur_field} FROM media_files WHERE entity_id=? AND role='image' ORDER BY relative_path COLLATE NOCASE",
            (entity_id,),
        ):
            relative_path, content_hash, *blur_hash = values
            candidate = Path(directory_rows[0][0]) / relative_path
            cached = cache.path(content_hash)
            if (
                local_artwork_type(candidate) == image_type
                and candidate.is_file()
                and cached
                and cached.is_file()
            ):
                return cached, blur_hash[0] if blur_hash else None
        return None

    def _merge_local_artwork(
        self, entity_id: str, language: str, metadata: dict
    ) -> dict:
        """Expose admitted local artwork when provider artwork is unavailable.

        The image route already gives local files precedence over provider
        assets.  Keep that same precedence in catalog metadata so cards and
        detail pages can advertise a usable Primary URL even when the
        provider projection has no artwork.
        """
        if not isinstance(metadata, dict):
            return metadata
        raw_images = metadata.get("images")
        images = (
            {
                key: dict(value) if isinstance(value, dict) else value
                for key, value in raw_images.items()
            }
            if isinstance(raw_images, dict)
            else {}
        )
        for image_type in LOCAL_ARTWORK_NAMES:
            local = self.local_artwork(entity_id, image_type)
            if local is None:
                continue
            image = dict(images.get(image_type) or {})
            image["url"] = (
                f"/api/catalog/items/{entity_id}/images/{image_type}"
                f"?language={language}&v={local[0].stem[:12]}"
            )
            if image_type == "Logo":
                image.pop("blurHash", None)
            else:
                image.pop("blurHash", None)
                if local[1]:
                    image["blurHash"] = local[1]
            images[image_type] = image
        value = dict(metadata)
        value["images"] = images
        return value

    def selected_image(
        self, user_id: str, entity_id: str, language: str, image_type: str
    ) -> dict | None:
        row = self.require_entity(user_id, entity_id)
        configured = MetadataLanguageSettings().get()
        language = normalize_metadata_locale(language)
        if language not in configured or image_type not in IMAGE_TYPES:
            raise HTTPException(400, "Unsupported metadata language or image type.")
        service = self._read_service()
        raw = service.resolve_raw(
            row[3],
            self._provider_ids(entity_id, row[3]),
            language,
            entity_id=entity_id,
        )
        return service.ready_artwork(
            row[3],
            self._provider_ids(entity_id, row[3]),
            raw.get("images", []),
            language,
            image_type,
            raw.get("originalLanguage"),
            service.providers(row[3]),
            prefer_no_language_for_backdrop=(
                MetadataLanguageSettings().prefer_no_language_for_backdrop()
            ),
        )

    def artist_artwork_references(
        self, user_id: str, entity_id: str
    ) -> list[tuple[str, int]]:
        enabled = ArtistArtworkSettings(self.db).get()
        if not any(enabled.values()):
            return []
        row = self.require_entity(user_id, entity_id)
        if row[3] != "artist" or not self._has_table("metadata_cache"):
            return []
        mbids = {
            entry["id"]
            for entry in self._provider_ids(entity_id, "artist")
            if entry["provider"] == "musicbrainz" and entry["type"] == "artist"
        }
        if len(mbids) != 1:
            return []
        mbid = next(iter(mbids))
        current_time = iso_now()
        cache_scope = (
            " FROM metadata_cache WHERE provider='musicbrainz' AND entity_type='artist' "
            "AND locale='' AND expires_at>?"
        )
        references = []
        for provider in (utaite_artwork, deezer_artwork):
            if not enabled[provider.NAME]:
                continue
            field = f"$.{provider.RELATION_ID_FIELD}"
            relation = (
                "CASE WHEN json_valid(payload) "
                f"THEN CASE WHEN json_type(payload,'{field}')='integer' "
                f"THEN json_extract(payload,'{field}') END END"
            )
            found = self.db.execute(
                "SELECT " + relation + cache_scope + " AND provider_id=?",
                (current_time, mbid),
            )
            artist_id = found[0][0] if found else None
            if not provider.valid_id(artist_id):
                continue
            reused = self.db.execute(
                "SELECT 1"
                + cache_scope
                + f" AND provider_id<>? AND {relation}=? LIMIT 1",
                (current_time, mbid, artist_id),
            )
            if not reused:
                references.append((provider.NAME, artist_id))
        return references

    @_catalog_read
    def item(self, user_id: str, entity_id: str, language: str) -> dict:
        row = self.require_entity(user_id, entity_id)
        self._preload_projected_states(user_id, [entity_id])
        self._preload_projected_metadata(user_id, [entity_id], language)
        metadata = self.metadata(user_id, entity_id, language, include_credits=True)[
            "metadata"
        ]
        if row[3] == "collection":
            allowed = self.allowed_libraries(user_id)
            placeholders = ",".join("?" for _ in allowed)
            children = (
                self.db.execute(
                    f"SELECT e.id FROM collection_members m JOIN library_entities e ON e.id=m.source_entity_id WHERE m.collection_entity_id=? AND e.library_id IN ({placeholders}) ORDER BY m.position,e.relative_path COLLATE NOCASE",
                    [entity_id, *allowed],
                )
                if allowed
                else []
            )
        else:
            try:
                children = self.db.execute(
                    "SELECT id FROM library_entities WHERE parent_id=? ORDER BY disc_number IS NULL,disc_number,track_number IS NULL,track_number,relative_path COLLATE NOCASE,id",
                    (entity_id,),
                )
            except Exception:
                children = self.db.execute(
                    "SELECT id FROM library_entities WHERE parent_id=? ORDER BY season_number,episode_number,track_number,relative_path COLLATE NOCASE",
                    (entity_id,),
                )
        return self._serialize(
            user_id, row, metadata, [child[0] for child in children], language=language
        )

    @_catalog_read
    def items_by_ids(
        self, user_id: str, entity_ids: list[str], language: str
    ) -> list[dict]:
        """Hydrate an ordered set of accessible catalog entities."""
        ids = list(dict.fromkeys(str(value) for value in entity_ids if value))
        allowed = self.allowed_libraries(user_id)
        if not ids or not allowed:
            return []
        rows_by_id: dict[str, tuple] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.db.execute(
                "SELECT id,library_id,parent_id,entity_type,relative_path,season_number,"
                "episode_number,episode_end_number,created_at,updated_at "
                f"FROM library_entities WHERE id IN ({placeholders})",
                chunk,
            )
            rows_by_id.update(
                {str(row[0]): row for row in rows if str(row[1]) in allowed}
            )
        selected = [
            rows_by_id[entity_id] for entity_id in ids if entity_id in rows_by_id
        ]
        return self._hydrate_rows(user_id, selected, language)

    def _relationship_graph(
        self, user_id: str
    ) -> tuple[
        dict[str, tuple[str | None, str]], dict[str, list[str]], dict[str, list[str]]
    ]:
        context = self._context(user_id)
        if context and context.graph is not None:
            return context.graph

        def load_graph():
            return self._relationship_graph_uncached(user_id)

        graph = context.measure("graph", load_graph) if context else load_graph()
        if context:
            context.graph = graph
        return graph

    def _relationship_graph_for_entity(
        self,
        user_id: str,
        entity_id: str,
        max_entities: int | None = None,
    ) -> tuple[
        dict[str, tuple[str | None, str]], dict[str, list[str]], dict[str, list[str]]
    ]:
        roots = list(
            dict.fromkeys([entity_id, *self._state_ancestor_ids(user_id, entity_id)])
        )
        root_values = ",".join("(?)" for _ in roots)
        collection_recursive = (
            " UNION SELECT member.source_entity_id FROM scoped collection "
            "JOIN collection_members member ON member.collection_entity_id=collection.id "
            "JOIN library_entities source ON source.id=member.source_entity_id "
            "JOIN user_library_access access ON access.user_id=? AND access.library_id=source.library_id"
            if self._has_table("collection_members")
            else ""
        )
        scope_cte = (
            f"WITH RECURSIVE roots(id) AS (VALUES {root_values}), scoped(id) AS ("
            "SELECT entity.id FROM roots JOIN library_entities entity ON entity.id=roots.id "
            "JOIN user_library_access access ON access.user_id=? AND access.library_id=entity.library_id "
            "UNION SELECT child.id FROM scoped parent JOIN library_entities child "
            "ON child.parent_id=parent.id JOIN user_library_access access "
            "ON access.user_id=? AND access.library_id=child.library_id"
            f"{collection_recursive}"
        )
        if max_entities is not None:
            scope_cte += f" LIMIT {int(max_entities) + 1}"
        scope_cte += ") "
        params = [*roots, user_id, user_id]
        if collection_recursive:
            params.append(user_id)
        rows = self.db.execute(
            scope_cte
            + "SELECT entity.id,entity.parent_id,entity.entity_type FROM scoped "
            "JOIN library_entities entity ON entity.id=scoped.id",
            params,
        )
        entities = {row[0]: (row[1], row[2]) for row in rows}
        children: dict[str, list[str]] = {}
        parents: dict[str, list[str]] = {}
        for entity_id_value, (parent_id, _) in entities.items():
            if parent_id in entities:
                children.setdefault(parent_id, []).append(entity_id_value)
                parents.setdefault(entity_id_value, []).append(parent_id)
        if self._has_table("collection_members"):
            memberships = self.db.execute(
                scope_cte
                + "SELECT member.collection_entity_id,member.source_entity_id "
                "FROM collection_members member JOIN scoped collection "
                "ON collection.id=member.collection_entity_id JOIN scoped source "
                "ON source.id=member.source_entity_id",
                params,
            )
            for collection_id, source_id in memberships:
                children.setdefault(collection_id, []).append(source_id)
                parents.setdefault(source_id, []).append(collection_id)
        return entities, children, parents

    def _preload_state_relationships(self, user_id: str, root_ids: list[str]) -> None:
        context = self._context(user_id)
        if context is None:
            return
        aggregate_types = {"series", "season", "collection", "artist", "release"}
        roots = []
        for entity_id in dict.fromkeys(root_ids):
            row = context.entity_rows.get(entity_id) or self._entity_row(entity_id)
            if row is None:
                continue
            context.entity_rows[entity_id] = row
            if (
                row[3] in aggregate_types
                and entity_id not in context.relationship_roots
                and entity_id not in context.incomplete_relationship_roots
            ):
                roots.append(entity_id)
        if not roots:
            return
        collection_roots = [
            entity_id
            for entity_id in roots
            if context.entity_rows[entity_id][3] == "collection"
        ]
        root_values = ",".join("(?)" for _ in roots)
        collection_recursive = (
            " UNION SELECT member.source_entity_id FROM scoped collection "
            "JOIN collection_members member ON member.collection_entity_id=collection.id "
            "JOIN library_entities source ON source.id=member.source_entity_id "
            "JOIN user_library_access access ON access.user_id=? AND access.library_id=source.library_id"
            if collection_roots and self._has_table("collection_members")
            else ""
        )
        recursive_sql = (
            f"WITH RECURSIVE roots(id) AS (VALUES {root_values}), scoped(id) AS ("
            "SELECT entity.id FROM roots JOIN library_entities entity ON entity.id=roots.id "
            "JOIN user_library_access access ON access.user_id=? AND access.library_id=entity.library_id "
            "UNION SELECT child.id FROM scoped parent JOIN library_entities child "
            "ON child.parent_id=parent.id JOIN user_library_access access "
            "ON access.user_id=? AND access.library_id=child.library_id"
            f"{collection_recursive} LIMIT ? ) "
        )
        params: list[object] = [*roots, user_id, user_id]
        if collection_recursive:
            params.append(user_id)
        params.append(HOME_STATE_RELATIONSHIP_SCAN_LIMIT + 1)
        rows = self.db.execute(
            recursive_sql
            + "SELECT entity.id,entity.parent_id,entity.entity_type FROM scoped "
            "JOIN library_entities entity ON entity.id=scoped.id",
            params,
        )
        if len(rows) > HOME_STATE_RELATIONSHIP_SCAN_LIMIT:
            context.incomplete_relationship_roots.update(roots)
            return
        context.relationship_roots.update(roots)
        scoped_entity_ids = {row[0] for row in rows}
        context.relationship_entities.update({row[0]: (row[1], row[2]) for row in rows})
        for entity_id, (parent_id, _) in ((row[0], (row[1], row[2])) for row in rows):
            if parent_id in scoped_entity_ids:
                context.relationship_children.setdefault(parent_id, []).append(
                    entity_id
                )
        if collection_recursive and context.relationship_entities:
            scoped_ids = list(scoped_entity_ids)
            for start in range(0, len(scoped_ids), 400):
                batch = scoped_ids[start : start + 400]
                placeholders = ",".join("?" for _ in batch)
                memberships = self.db.execute(
                    "SELECT collection_entity_id,source_entity_id FROM collection_members "
                    f"WHERE collection_entity_id IN ({placeholders}) "
                    f"AND source_entity_id IN ({placeholders})",
                    [*batch, *batch],
                )
                for collection_id, source_id in memberships:
                    context.relationship_children.setdefault(collection_id, []).append(
                        source_id
                    )
        self._preload_projected_states(user_id, list(context.relationship_entities))

    def _relationship_graph_uncached(
        self, user_id: str
    ) -> tuple[
        dict[str, tuple[str | None, str]], dict[str, list[str]], dict[str, list[str]]
    ]:
        allowed = self.allowed_libraries(user_id)
        if not allowed:
            return {}, {}, {}
        placeholders = ",".join("?" for _ in allowed)
        rows = self.db.execute(
            f"SELECT id,parent_id,entity_type FROM library_entities WHERE library_id IN ({placeholders})",
            list(allowed),
        )
        entities = {row[0]: (row[1], row[2]) for row in rows}
        children: dict[str, list[str]] = {}
        parents: dict[str, list[str]] = {}
        for entity_id, (parent_id, _) in entities.items():
            if parent_id in entities:
                children.setdefault(parent_id, []).append(entity_id)
                parents.setdefault(entity_id, []).append(parent_id)
        if self._has_table("collection_members"):
            membership_rows = self.db.execute(
                f"SELECT m.collection_entity_id,m.source_entity_id FROM collection_members m JOIN library_entities c ON c.id=m.collection_entity_id JOIN library_entities s ON s.id=m.source_entity_id WHERE c.library_id IN ({placeholders}) AND s.library_id IN ({placeholders})",
                [*allowed, *allowed],
            )
            for collection_id, source_id in membership_rows:
                if collection_id in entities and source_id in entities:
                    children.setdefault(collection_id, []).append(source_id)
                    parents.setdefault(source_id, []).append(collection_id)
        return entities, children, parents

    @staticmethod
    def _walk_children(entity_id: str, children: dict[str, list[str]]) -> list[str]:
        found: list[str] = []
        pending = list(children.get(entity_id, []))
        visited = {entity_id}
        while pending:
            child_id = pending.pop()
            if child_id in visited:
                continue
            visited.add(child_id)
            found.append(child_id)
            pending.extend(children.get(child_id, []))
        return found

    @staticmethod
    def _walk_parents(entity_id: str, parents: dict[str, list[str]]) -> list[str]:
        found: list[str] = []
        pending = list(parents.get(entity_id, []))
        visited = {entity_id}
        while pending:
            parent_id = pending.pop()
            if parent_id in visited:
                continue
            visited.add(parent_id)
            found.append(parent_id)
            pending.extend(parents.get(parent_id, []))
        return found

    def _playable_descendants(
        self,
        entity_id: str,
        entities: dict[str, tuple[str | None, str]],
        children: dict[str, list[str]],
    ) -> list[str]:
        context = self._read_context.get()
        if context and entity_id in context.playable_descendants:
            return context.playable_descendants[entity_id]
        leaf_types = {"movie", "episode", "track", "release"}
        result: list[str] = []
        for descendant_id in [entity_id, *self._walk_children(entity_id, children)]:
            if children.get(descendant_id):
                continue
            if entities.get(descendant_id, (None, ""))[1] in leaf_types:
                result.append(descendant_id)
        if context:
            context.playable_descendants[entity_id] = result
        return result

    def _state_rows(self, user_id: str) -> dict[str, tuple]:
        context = self._context(user_id)
        if context and context.direct_states is not None:
            return context.direct_states
        allowed = self.allowed_libraries(user_id)
        if not allowed:
            return {}
        placeholders = ",".join("?" for _ in allowed)

        def load_states():
            rows = self.db.execute(
                f"SELECT s.entity_id,s.favorite,s.played,s.play_count,s.position_seconds,s.duration_seconds,s.last_played_at "
                f"FROM user_item_state s JOIN library_entities e ON e.id=s.entity_id "
                f"WHERE s.user_id=? AND e.library_id IN ({placeholders})",
                [user_id, *allowed],
            )
            return {row[0]: row[1:] for row in rows}

        values = (
            context.measure("state_preload", load_states) if context else load_states()
        )
        if context:
            context.direct_states = values
        return values

    def _state_row(self, user_id: str, entity_id: str, cursor=None):
        context = self._context(user_id)
        if cursor is None and context and context.direct_states is not None:
            if entity_id in context.direct_states:
                return context.direct_states[entity_id]
        query = "SELECT favorite,played,play_count,position_seconds,duration_seconds,last_played_at FROM user_item_state WHERE user_id=? AND entity_id=?"
        rows = (
            cursor.execute(query, (user_id, entity_id)).fetchall()
            if cursor
            else self.db.execute(query, (user_id, entity_id))
        )
        return rows[0] if rows else None

    @staticmethod
    def _direct_state(row) -> dict:
        if not row:
            return {
                "favorite": False,
                "played": False,
                "following": False,
                "playCount": 0,
                "positionSeconds": 0,
                "durationSeconds": 0,
                "playedPercentage": None,
            }
        position = max(0.0, float(row[3] or 0))
        duration = max(0.0, float(row[4] or 0))
        percentage = (
            None
            if position <= 0 or duration <= 0
            else min(100.0, position / duration * 100)
        )
        return {
            "favorite": bool(row[0]),
            "played": bool(row[1]),
            "following": False,
            "playCount": int(row[2] or 0),
            "positionSeconds": position,
            "durationSeconds": duration,
            "playedPercentage": percentage,
            "lastPlayedAt": row[5],
        }

    def _following_for_entity(self, user_id: str, entity_id: str) -> bool:
        context = self._context(user_id)
        if context is not None and entity_id in context.following_states:
            return context.following_states[entity_id]
        row = self._entity_row(entity_id)
        if not row or row[3] not in {"movie", "series", "artist"}:
            value = False
        else:
            from app.notifications import FollowService

            try:
                value = FollowService(self.db).following_for_entity(user_id, entity_id)
            except HTTPException:
                value = False
        if context is not None:
            context.following_states[entity_id] = value
        return value

    def _state(self, user_id: str, entity_id: str) -> dict:
        context = self._context(user_id)
        if context and entity_id in context.resolved_states:
            return dict(context.resolved_states[entity_id])
        if context and entity_id in context.projected_states:
            row = context.projected_states[entity_id]
            direct = self._direct_state(
                (row[0], row[1], row[2], row[5], row[6], row[7])
            )
            direct["played"] = bool(row[3]) and not bool(row[4])
            direct["playedPercentage"] = None
            direct["unplayedItemCount"] = int(row[4])
            direct["following"] = self._following_for_entity(user_id, entity_id)
            context.resolved_states[entity_id] = dict(direct)
            return direct
        if context and entity_id in context.empty_state_counts:
            direct = self._direct_state(None)
            direct["played"] = False
            direct["playedPercentage"] = None
            direct["unplayedItemCount"] = context.empty_state_counts[entity_id]
            direct["following"] = self._following_for_entity(user_id, entity_id)
            context.resolved_states[entity_id] = dict(direct)
            return direct
        row = self._state_row(user_id, entity_id)
        if context and entity_id in context.incomplete_relationship_roots:
            context.resolved_states[entity_id] = dict(self._direct_state(row))
            return self._direct_state(row)
        if context and entity_id in context.relationship_roots:
            entities = context.relationship_entities
            children = context.relationship_children
        else:
            entities, children, _ = self._relationship_graph_for_entity(
                user_id,
                entity_id,
                max_entities=HOME_STATE_RELATIONSHIP_SCAN_LIMIT,
            )
        direct = self._direct_state(row)
        direct["following"] = self._following_for_entity(user_id, entity_id)
        if len(entities) > HOME_STATE_RELATIONSHIP_SCAN_LIMIT:
            if context:
                context.resolved_states[entity_id] = dict(direct)
            return direct
        leaves = self._playable_descendants(entity_id, entities, children)
        if not leaves or (len(leaves) == 1 and leaves[0] == entity_id):
            if entities.get(entity_id, (None, ""))[1] in {
                "series",
                "season",
                "collection",
                "artist",
                "release",
            }:
                direct["played"] = False
                direct["playedPercentage"] = None
                direct["unplayedItemCount"] = 0
            if context:
                context.resolved_states[entity_id] = dict(direct)
            return direct
        if context:
            self._preload_projected_states(user_id, leaves)
        leaf_states = [
            self._direct_state(self._state_row(user_id, leaf_id)) for leaf_id in leaves
        ]
        direct["played"] = bool(leaf_states) and all(
            state["played"] for state in leaf_states
        )
        direct["unplayedItemCount"] = sum(not state["played"] for state in leaf_states)
        direct["playedPercentage"] = None
        if context:
            context.resolved_states[entity_id] = dict(direct)
        return direct

    def _leaf_state(self, user_id: str, entity_id: str) -> dict:
        context = self._context(user_id)
        if context:
            cached = context.resolved_states.get(entity_id)
            if cached is not None:
                return dict(cached)
            projected = context.projected_states.get(entity_id)
            if projected is not None:
                value = self._direct_state(
                    (
                        projected[0],
                        projected[1],
                        projected[2],
                        projected[5],
                        projected[6],
                        projected[7],
                    )
                )
                value["following"] = self._following_for_entity(user_id, entity_id)
                context.resolved_states[entity_id] = dict(value)
                return value
            value = self._direct_state(self._state_row(user_id, entity_id))
            value["following"] = self._following_for_entity(user_id, entity_id)
            context.resolved_states[entity_id] = dict(value)
            return value
        value = self._direct_state(self._state_row(user_id, entity_id))
        value["following"] = self._following_for_entity(user_id, entity_id)
        return value

    def _preload_projected_states(self, user_id: str, entity_ids: list[str]) -> None:
        context = self._context(user_id)
        if context is None or not entity_ids:
            return
        missing = [
            entity_id
            for entity_id in dict.fromkeys(entity_ids)
            if entity_id not in context.projected_states
            and not (
                context.direct_states is not None and entity_id in context.direct_states
            )
        ]
        if not missing:
            return
        if context.direct_states is None:
            context.direct_states = {}
        for start in range(0, len(missing), 400):
            batch = missing[start : start + 400]
            batch_placeholders = ",".join("?" for _ in batch)
            if self._read_model_ready() and self._has_table("catalog_user_summary"):
                rows = self.db.execute(
                    "SELECT e.id,COALESCE(s.favorite,0),COALESCE(s.played,0),COALESCE(s.play_count,0),"
                    "COALESCE(u.played_leaf_count,0),COALESCE(x.playable_leaf_count,0),"
                    "COALESCE(s.position_seconds,0),COALESCE(s.duration_seconds,0),s.last_played_at "
                    "FROM library_entities e JOIN catalog_entity_summary x ON x.entity_id=e.id "
                    "LEFT JOIN user_item_state s ON s.user_id=? AND s.entity_id=e.id "
                    "LEFT JOIN catalog_user_summary u ON u.user_id=? AND u.entity_id=e.id "
                    f"WHERE e.id IN ({batch_placeholders})",
                    [user_id, user_id, *batch],
                )
                context.projected_states.update(
                    {
                        row[0]: (
                            row[1],
                            bool(row[2])
                            or (int(row[4]) == int(row[5]) and int(row[5]) > 0),
                            row[3],
                            row[4],
                            max(0, int(row[5]) - int(row[4])),
                            row[6],
                            row[7],
                            row[8],
                        )
                        for row in rows
                    }
                )
            remaining = [
                entity_id
                for entity_id in batch
                if entity_id not in context.projected_states
            ]
            if not remaining:
                continue
            if self._has_table("catalog_user_rollups") and remaining:
                remaining_placeholders = ",".join("?" for _ in remaining)
                rows = self.db.execute(
                    "SELECT entity_id,favorite,played,play_count,played_leaf_count,unplayed_leaf_count,position_seconds,duration_seconds,last_played_at "
                    "FROM catalog_user_rollups "
                    f"WHERE user_id=? AND entity_id IN ({remaining_placeholders})",
                    [user_id, *remaining],
                )
                context.projected_states.update({row[0]: row[1:] for row in rows})
                remaining = [
                    entity_id
                    for entity_id in remaining
                    if entity_id not in context.projected_states
                ]
            if not remaining:
                continue
            remaining_placeholders = ",".join("?" for _ in remaining)
            rows = self.db.execute(
                "SELECT s.entity_id,s.favorite,s.played,s.play_count,s.position_seconds,s.duration_seconds,s.last_played_at "
                "FROM user_item_state s "
                f"WHERE s.user_id=? AND s.entity_id IN ({remaining_placeholders})",
                [user_id, *remaining],
            )
            context.direct_states.update({row[0]: row[1:] for row in rows})
            for entity_id in remaining:
                context.direct_states.setdefault(entity_id, None)

    def _preload_projected_metadata(
        self, user_id: str, entity_ids: list[str], language: str
    ) -> None:
        context = self._context(user_id)
        if context is None or not entity_ids:
            return
        language = normalize_metadata_locale(language)
        missing = list(
            dict.fromkeys(
                entity_id
                for entity_id in entity_ids
                if (entity_id, language) not in context.projected_metadata_loaded
            )
        )
        if not missing:
            return
        placeholders = ",".join("?" for _ in missing)
        table = (
            "catalog_item_projection"
            if self._read_model_ready() and self._has_table("catalog_item_projection")
            else (
                "catalog_metadata_projection"
                if self._has_table("catalog_metadata_projection")
                else None
            )
        )
        if table is None:
            return
        rows = self.db.execute(
            f"SELECT entity_id,payload FROM {table} WHERE locale=? AND entity_id IN ({placeholders})",
            [language, *missing],
        )
        context.projected_metadata_loaded.update(
            (entity_id, language) for entity_id in missing
        )
        for entity_id, payload in rows:
            try:
                value = json.loads(payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(value, dict):
                context.projected_metadata[(entity_id, language)] = value

    def _seed_hydration_rows(
        self, user_id: str, rows: list[tuple], language: str
    ) -> None:
        context = self._context(user_id)
        if context is None or not rows:
            return
        context.selected_rows += len(rows)
        context.entity_rows.update({row[0]: row for row in rows})
        parent_ids = {row[2] for row in rows if row[2]}
        for _ in range(2):
            missing = [
                entity_id
                for entity_id in parent_ids
                if entity_id not in context.entity_rows
            ]
            if not missing:
                break
            placeholders = ",".join("?" for _ in missing)
            parent_rows = self.db.execute(
                f"SELECT id,library_id,parent_id,entity_type,relative_path,season_number,episode_number,episode_end_number,created_at,updated_at "
                f"FROM library_entities WHERE id IN ({placeholders})",
                missing,
            )
            context.entity_rows.update({row[0]: row for row in parent_rows})
            parent_ids.update(row[2] for row in parent_rows if row[2])
        self._preload_state_relationships(user_id, [row[0] for row in rows])
        self._preload_projected_states(user_id, list(context.entity_rows))
        self._preload_projected_metadata(user_id, list(context.entity_rows), language)
        self._preload_provider_ids(list(context.entity_rows))
        artist_ids = [
            row[0]
            for row in rows
            if row[3] == "artist" and row[0] not in context.artist_follow_identities
        ]
        if artist_ids:
            context.artist_follow_identities.update(
                self._artist_follow_identity_batch(user_id, artist_ids)
            )

    def _hydrate_rows(
        self,
        user_id: str,
        rows: list[tuple],
        language: str,
        dates: dict[str, dict] | None = None,
    ) -> list[dict]:
        self._seed_hydration_rows(user_id, rows, language)
        series_names: dict[str, str] = {}

        def episode_series_name(row) -> str | None:
            if row[3] != "episode" or not row[2]:
                return None
            season = self._entity_row(row[2])
            series_id = season[2] if season else None
            return self._home_series_name(user_id, language, series_id, series_names)

        return [
            self._serialize(
                user_id,
                row,
                self.metadata(user_id, row[0], language)["metadata"],
                dates=(dates or {}).get(row[0]),
                series_name=episode_series_name(row),
                language=language,
            )
            for row in rows
        ]

    def _projected_page_rows(
        self,
        library_id: str,
        parent_id: str | None,
        language: str,
        sort_by: str | None,
        sort_order: str,
        page: int,
        page_size: int,
        total: int,
    ) -> list[tuple] | None:
        if not self._has_table("catalog_metadata_projection") or total == 0:
            return None
        complete = self.db.execute(
            "SELECT COUNT(*) FROM library_entities e "
            "JOIN catalog_metadata_projection p ON p.entity_id=e.id AND p.locale=? "
            "WHERE e.library_id=? AND e.parent_id IS ?",
            (language, library_id, parent_id),
        )
        if not complete or int(complete[0][0] or 0) != total:
            return None
        sort_key = {
            "rating": "CAST(json_extract(p.payload, '$.communityRating') AS REAL)",
            "release": "json_extract(p.payload, '$.date')",
            "runtime": "CAST(json_extract(p.payload, '$.runtimeMinutes') AS REAL)",
        }.get(sort_by, "json_extract(p.payload, '$.title')")
        direction = "DESC" if sort_order.lower() == "descending" else "ASC"
        offset = max(0, page - 1) * page_size
        return self.db.execute(
            "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
            "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
            "FROM library_entities e "
            "JOIN catalog_metadata_projection p ON p.entity_id=e.id AND p.locale=? "
            "WHERE e.library_id=? AND e.parent_id IS ? "
            f"ORDER BY COALESCE({sort_key}, '') {direction}, "
            f"COALESCE(json_extract(p.payload, '$.title'), '') {direction}, e.id {direction} "
            "LIMIT ? OFFSET ?",
            (language, library_id, parent_id, page_size, offset),
        )

    def _list_collection_members_read_model(
        self,
        user_id: str,
        collection_id: str,
        language: str,
        *,
        page: int,
        page_size: int,
        sort_by: str | None,
        sort_order: str,
        genre_keys: list[str],
        rating_keys: list[str],
        genre_values: list[str],
        year_from: int | None,
        year_to: int | None,
        watch_state: str | None,
        favorites_only: bool,
        artist_keys: list[str],
        album_artist_keys: list[str],
        album_type_keys: list[str],
    ) -> dict:
        allowed = sorted(self.allowed_libraries(user_id))
        empty = {"items": [], "page": page, "pageSize": page_size, "total": 0}
        if not allowed or not self._has_table("collection_members"):
            return empty

        placeholders = ",".join("?" for _ in allowed)
        member_tables = ["collection_members"]
        if self._has_table("catalog_collection_member_projection"):
            member_tables.insert(0, "catalog_collection_member_projection")
        direction = "DESC" if sort_order.lower() == "descending" else "ASC"
        tie_direction = "ASC" if direction == "DESC" else "DESC"
        sort_columns = {
            "added": "COALESCE(s.added_sort_ns, 0)",
            "lastAdded": "COALESCE(s.last_added_sort_ns, 0)",
            "rating": "p.rating_sort",
            "title": "p.title_sort",
            "release": "p.release_sort",
            "runtime": "p.runtime_sort",
        }
        sort_column = sort_columns.get(sort_by)
        order = (
            f"{sort_column} {direction},p.title_sort {tie_direction},p.entity_id {tie_direction}"
            if sort_column
            else "m.position ASC,e.id ASC"
        )
        summary_join = (
            " LEFT JOIN catalog_entity_summary s ON s.entity_id=e.id"
            if sort_by in {"added", "lastAdded"}
            else ""
        )
        from_clause = (
            "FROM {member_table} m "
            "JOIN catalog_item_projection p ON p.entity_id=m.source_entity_id AND p.locale=? "
            "JOIN library_entities e ON e.id=p.entity_id" + summary_join
        )
        where_clause = (
            f"WHERE m.collection_entity_id=? AND p.library_id IN ({placeholders})"
        )
        filter_clause, filter_params = self._catalog_filter_clause(
            genre_keys,
            rating_keys,
            user_id=user_id,
            genre_values=genre_values,
            year_from=year_from,
            year_to=year_to,
            watch_state=watch_state,
            favorites_only=favorites_only,
            artist_keys=artist_keys,
            album_artist_keys=album_artist_keys,
            album_type_keys=album_type_keys,
        )
        where_clause += filter_clause

        def read_rows(member_table: str):
            total_rows = self.db.execute(
                "SELECT COUNT(*) "
                + from_clause.format(member_table=member_table)
                + " "
                + where_clause,
                [language, collection_id, *allowed, *filter_params],
            )
            total = int(total_rows[0][0] or 0) if total_rows else 0
            offset = max(0, page - 1) * page_size
            rows = self.db.execute(
                "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,"
                "e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
                + from_clause.format(member_table=member_table)
                + " "
                + where_clause
                + f" ORDER BY {order} LIMIT ? OFFSET ?",
                [language, collection_id, *allowed, *filter_params, page_size, offset],
            )
            return total, rows

        total, rows = read_rows(member_tables[0])
        if total == 0 and len(member_tables) > 1:
            total, rows = read_rows(member_tables[1])
        if not rows:
            return {"items": [], "page": page, "pageSize": page_size, "total": total}

        ids = [row[0] for row in rows]
        date_placeholders = ",".join("?" for _ in ids)
        date_rows = self.db.execute(
            "SELECT e.id,e.created_at,s.added_sort_ns,s.last_added_sort_ns "
            "FROM library_entities e LEFT JOIN catalog_entity_summary s ON s.entity_id=e.id "
            f"WHERE e.id IN ({date_placeholders})",
            ids,
        )
        dates = {
            row[0]: {
                "addedAt": _date_from_ns(row[2]) or row[1],
                "lastAddedAt": _date_from_ns(row[3]) or row[1],
            }
            for row in date_rows
        }
        values = self._hydrate_rows(
            user_id, [row[:10] for row in rows], language, dates
        )
        return {"items": values, "page": page, "pageSize": page_size, "total": total}

    def _list_collection_members_legacy(
        self,
        user_id: str,
        collection_id: str,
        language: str,
        *,
        page: int,
        page_size: int,
        genre_keys: list[str],
        rating_keys: list[str],
        year_from: int | None,
        year_to: int | None,
        watch_state: str | None,
        favorites_only: bool,
        artist_keys: list[str],
        album_artist_keys: list[str],
        album_type_keys: list[str],
    ) -> dict:
        allowed = sorted(self.allowed_libraries(user_id))
        empty = {"items": [], "page": page, "pageSize": page_size, "total": 0}
        if not allowed or not self._has_table("collection_members"):
            return empty
        placeholders = ",".join("?" for _ in allowed)
        rows = self.db.execute(
            "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,"
            "e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
            "FROM collection_members m JOIN library_entities e ON e.id=m.source_entity_id "
            f"WHERE m.collection_entity_id=? AND e.library_id IN ({placeholders}) "
            "ORDER BY m.position ASC,e.id ASC",
            [collection_id, *allowed],
        )
        values = self._hydrate_rows(user_id, [row[:10] for row in rows], language)
        if (
            genre_keys
            or rating_keys
            or year_from is not None
            or year_to is not None
            or watch_state
            or favorites_only
            or artist_keys
            or album_artist_keys
            or album_type_keys
        ):
            values = [
                value
                for value in values
                if _catalog_metadata_matches(
                    value.get("metadata") or {},
                    genre_keys,
                    rating_keys,
                    year_from=year_from,
                    year_to=year_to,
                    watch_state=watch_state,
                    favorites_only=favorites_only,
                    user_state=value.get("userState"),
                    artist_keys=artist_keys,
                    album_artist_keys=album_artist_keys,
                    album_type_keys=album_type_keys,
                )
            ]
        total = len(values)
        offset = max(0, page - 1) * page_size
        return {
            "items": values[offset : offset + page_size],
            "page": page,
            "pageSize": page_size,
            "total": total,
        }

    def _catalog_filter_clause(
        self,
        genre_keys: list[str],
        rating_keys: list[str],
        *,
        user_id: str,
        projection_alias: str = "p",
        genre_values: list[str] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        watch_state: str | None = None,
        favorites_only: bool = False,
        artist_keys: list[str] | None = None,
        album_artist_keys: list[str] | None = None,
        album_type_keys: list[str] | None = None,
    ) -> tuple[str, list[object]]:
        clauses = []
        params: list[object] = []
        if genre_keys:
            if self._has_table("catalog_item_genres"):
                placeholders = ",".join("?" for _ in genre_keys)
                clauses.append(
                    "EXISTS (SELECT 1 FROM catalog_item_genres genre_filter "
                    f"WHERE genre_filter.entity_id={projection_alias}.entity_id "
                    f"AND genre_filter.locale={projection_alias}.locale "
                    f"AND genre_filter.genre_key IN ({placeholders}))"
                )
                params.extend(genre_keys)
            else:
                values = [
                    value.strip().casefold()
                    for value in (genre_values or [])
                    if value.strip()
                ]
                if values:
                    placeholders = ",".join("?" for _ in values)
                    clauses.append(
                        "EXISTS (SELECT 1 FROM json_each(COALESCE("
                        f"json_extract({projection_alias}.payload,'$.genres'),"
                        f"json_extract({projection_alias}.payload,'$.tags'),'[]')) genre_filter "
                        "WHERE lower(trim(CAST(genre_filter.value AS TEXT))) "
                        f"IN ({placeholders}))"
                    )
                    params.extend(values)
        if rating_keys:
            placeholders = ",".join("?" for _ in rating_keys)
            clauses.append(
                f"catalog_label_key(json_extract({projection_alias}.payload,'$.officialRating')) "
                f"IN ({placeholders})"
            )
            params.extend(rating_keys)
        if year_from is not None or year_to is not None:
            year_values = ",".join(
                f"json_extract({projection_alias}.payload,'$.{field}')"
                for field in CATALOG_FILTER_YEAR_FIELDS
            )
            year_expression = f"catalog_filter_year({year_values})"
            if year_from is not None and year_to is not None:
                clauses.append(f"{year_expression} BETWEEN ? AND ?")
                params.extend((year_from, year_to))
            elif year_from is not None:
                clauses.append(f"{year_expression} >= ?")
                params.append(year_from)
            else:
                clauses.append(f"{year_expression} <= ?")
                params.append(year_to)
        if favorites_only:
            clauses.append(
                "EXISTS (SELECT 1 FROM user_item_state favorite_filter "
                f"WHERE favorite_filter.user_id=? AND favorite_filter.entity_id={projection_alias}.entity_id "
                "AND favorite_filter.favorite=1)"
            )
            params.append(user_id)
        if watch_state in {"watched", "unwatched"}:
            if (
                self._read_model_ready()
                and self._has_table("catalog_user_summary")
                and self._has_table("catalog_entity_summary")
            ):
                played_predicate = (
                    "EXISTS (SELECT 1 FROM catalog_user_summary watch_filter "
                    "JOIN catalog_entity_summary entity_filter "
                    "ON entity_filter.entity_id=watch_filter.entity_id "
                    f"WHERE watch_filter.user_id=? AND watch_filter.entity_id={projection_alias}.entity_id "
                    "AND entity_filter.playable_leaf_count>0 "
                    "AND watch_filter.played_leaf_count=entity_filter.playable_leaf_count)"
                )
            else:
                played_predicate = (
                    "EXISTS (SELECT 1 FROM user_item_state watch_filter "
                    f"WHERE watch_filter.user_id=? AND watch_filter.entity_id={projection_alias}.entity_id "
                    "AND watch_filter.played=1)"
                )
            params.append(user_id)
            clauses.append(
                played_predicate
                if watch_state == "watched"
                else f"NOT ({played_predicate})"
            )
        if artist_keys:
            placeholders = ",".join("?" for _ in artist_keys)
            artist_values = (
                "SELECT CASE WHEN artist_filter.type='object' "
                "THEN json_extract(artist_filter.value,'$.name') "
                "ELSE artist_filter.value END AS name "
                f"FROM json_each(COALESCE(json_extract({projection_alias}.payload,'$.artists'),'[]')) artist_filter "
                "UNION ALL "
                "SELECT CASE WHEN contributing_filter.type='object' "
                "THEN json_extract(contributing_filter.value,'$.name') "
                "ELSE contributing_filter.value END AS name "
                f"FROM json_each(COALESCE(json_extract({projection_alias}.payload,'$.contributingArtists'),'[]')) contributing_filter "
                "UNION ALL "
                f"SELECT json_extract({projection_alias}.payload,'$.albumArtist')"
            )
            clauses.append(
                "EXISTS (SELECT 1 FROM ("
                + artist_values
                + ") music_artist_filter WHERE catalog_label_key(music_artist_filter.name) "
                + f"IN ({placeholders}))"
            )
            params.extend(artist_keys)
        if album_artist_keys:
            placeholders = ",".join("?" for _ in album_artist_keys)
            clauses.append(
                f"catalog_label_key(json_extract({projection_alias}.payload,'$.albumArtist')) "
                f"IN ({placeholders})"
            )
            params.extend(album_artist_keys)
        if album_type_keys:
            placeholders = ",".join("?" for _ in album_type_keys)
            clauses.append(
                "(catalog_label_key(json_extract("
                f"{projection_alias}.payload,'$.albumType')) IN ({placeholders}) OR "
                "EXISTS (SELECT 1 FROM json_each(COALESCE("
                f"json_extract({projection_alias}.payload,'$.albumSecondaryTypes'),'[]')) album_type_filter "
                f"WHERE catalog_label_key(album_type_filter.value) IN ({placeholders})))"
            )
            params.extend(album_type_keys)
            params.extend(album_type_keys)
        return "".join(f" AND ({clause})" for clause in clauses), params

    @_catalog_read
    def library_filter_options(
        self,
        user_id: str,
        language: str,
        library_id: str | None = None,
        *,
        music_albums: bool = False,
    ) -> dict:
        if library_id is not None:
            library = self.require_library(user_id, library_id)
            if music_albums and library["type"] != "music":
                raise HTTPException(404, "Music library not found.")
            allowed = {library_id}
        else:
            allowed = {
                library["id"]
                for library in self.libraries(user_id)
                if not music_albums or library["type"] == "music"
            }
        if not allowed:
            return {
                "genres": [],
                "officialRatings": [],
                "artists": [],
                "albumArtists": [],
                "albumTypes": [],
            }

        locale = normalize_metadata_locale(language)
        library_ids = sorted(allowed)
        placeholders = ",".join("?" for _ in library_ids)
        genre_rows = []
        rating_rows = []
        artist_rows = []
        album_artist_rows = []
        album_type_rows = []
        can_read_projection = self._read_model_ready() and self._has_table(
            "catalog_item_projection"
        )
        has_music_page = music_albums and self._has_table("catalog_music_album_page")
        if can_read_projection and (not music_albums or has_music_page):
            if has_music_page:
                genre_params = [locale, *library_ids]
                if self._has_table("catalog_item_genres"):
                    genre_rows = self.db.execute(
                        "SELECT DISTINCT g.genre_key,g.genre_name "
                        "FROM catalog_item_genres g "
                        "JOIN catalog_music_album_page album_page "
                        "ON album_page.release_id=g.entity_id AND album_page.locale=g.locale "
                        f"WHERE album_page.locale=? AND album_page.library_id IN ({placeholders})",
                        genre_params,
                    )
                else:
                    genre_rows = self.db.execute(
                        "SELECT DISTINCT json_each.key,json_each.value "
                        "FROM catalog_music_album_page album_page "
                        "JOIN catalog_item_projection p ON p.entity_id=album_page.release_id "
                        "AND p.locale=album_page.locale "
                        "JOIN json_each(COALESCE(json_extract(p.payload,'$.genres'),"
                        "json_extract(p.payload,'$.tags'),'[]')) json_each "
                        f"WHERE album_page.locale=? AND album_page.library_id IN ({placeholders})",
                        genre_params,
                    )
                rating_rows = self.db.execute(
                    "SELECT DISTINCT trim(json_extract(p.payload,'$.officialRating')) "
                    "FROM catalog_music_album_page album_page "
                    "JOIN catalog_item_projection p ON p.entity_id=album_page.release_id "
                    "AND p.locale=album_page.locale "
                    f"WHERE album_page.locale=? AND album_page.library_id IN ({placeholders}) "
                    "AND trim(COALESCE(json_extract(p.payload,'$.officialRating'),''))<>''",
                    genre_params,
                )
                artist_rows = self.db.execute(
                    "SELECT DISTINCT trim(music_artist.name) FROM ("
                    "SELECT CASE WHEN artist_filter.type='object' "
                    "THEN json_extract(artist_filter.value,'$.name') "
                    "ELSE artist_filter.value END AS name "
                    "FROM catalog_music_album_page album_page "
                    "JOIN catalog_item_projection p ON p.entity_id=album_page.release_id "
                    "AND p.locale=album_page.locale "
                    "JOIN json_each(COALESCE(json_extract(p.payload,'$.artists'),'[]')) artist_filter "
                    "WHERE album_page.locale=? AND album_page.library_id IN ("
                    + placeholders
                    + ") UNION ALL SELECT CASE WHEN contributing_filter.type='object' "
                    "THEN json_extract(contributing_filter.value,'$.name') "
                    "ELSE contributing_filter.value END AS name "
                    "FROM catalog_music_album_page album_page "
                    "JOIN catalog_item_projection p ON p.entity_id=album_page.release_id "
                    "AND p.locale=album_page.locale "
                    "JOIN json_each(COALESCE(json_extract(p.payload,'$.contributingArtists'),'[]')) contributing_filter "
                    "WHERE album_page.locale=? AND album_page.library_id IN ("
                    + placeholders
                    + ") UNION ALL SELECT json_extract(p.payload,'$.albumArtist') "
                    "FROM catalog_music_album_page album_page "
                    "JOIN catalog_item_projection p ON p.entity_id=album_page.release_id "
                    "AND p.locale=album_page.locale "
                    "WHERE album_page.locale=? AND album_page.library_id IN ("
                    + placeholders
                    + ")) music_artist WHERE COALESCE(trim(music_artist.name),'')<>''",
                    [*genre_params, *genre_params, *genre_params],
                )
                album_artist_rows = self.db.execute(
                    "SELECT DISTINCT trim(json_extract(p.payload,'$.albumArtist')) "
                    "FROM catalog_music_album_page album_page "
                    "JOIN catalog_item_projection p ON p.entity_id=album_page.release_id "
                    "AND p.locale=album_page.locale "
                    f"WHERE album_page.locale=? AND album_page.library_id IN ({placeholders}) "
                    "AND trim(COALESCE(json_extract(p.payload,'$.albumArtist'),''))<>''",
                    genre_params,
                )
                album_type_rows = self.db.execute(
                    "SELECT DISTINCT trim(music_type.value) FROM ("
                    "SELECT json_extract(p.payload,'$.albumType') AS value "
                    "FROM catalog_music_album_page album_page "
                    "JOIN catalog_item_projection p ON p.entity_id=album_page.release_id "
                    "AND p.locale=album_page.locale "
                    "WHERE album_page.locale=? AND album_page.library_id IN ("
                    + placeholders
                    + ") UNION ALL SELECT album_type.value "
                    "FROM catalog_music_album_page album_page "
                    "JOIN catalog_item_projection p ON p.entity_id=album_page.release_id "
                    "AND p.locale=album_page.locale "
                    "JOIN json_each(COALESCE(json_extract(p.payload,'$.albumSecondaryTypes'),'[]')) album_type "
                    "WHERE album_page.locale=? AND album_page.library_id IN ("
                    + placeholders
                    + ")) music_type WHERE COALESCE(trim(music_type.value),'')<>''",
                    [*genre_params, *genre_params],
                )
            else:
                base_params = [locale, *library_ids]
                if self._has_table("catalog_item_genres"):
                    genre_rows = self.db.execute(
                        "SELECT DISTINCT g.genre_key,g.genre_name "
                        "FROM catalog_item_genres g "
                        "JOIN catalog_item_projection p ON p.entity_id=g.entity_id "
                        "AND p.locale=g.locale "
                        f"WHERE p.locale=? AND p.library_id IN ({placeholders}) "
                        "AND p.parent_id IS NULL",
                        base_params,
                    )
                else:
                    genre_rows = self.db.execute(
                        "SELECT DISTINCT json_each.key,json_each.value "
                        "FROM catalog_item_projection p "
                        "JOIN json_each(COALESCE(json_extract(p.payload,'$.genres'),"
                        "json_extract(p.payload,'$.tags'),'[]')) json_each "
                        f"WHERE p.locale=? AND p.library_id IN ({placeholders}) "
                        "AND p.parent_id IS NULL",
                        base_params,
                    )
                rating_rows = self.db.execute(
                    "SELECT DISTINCT trim(json_extract(p.payload,'$.officialRating')) "
                    "FROM catalog_item_projection p "
                    f"WHERE p.locale=? AND p.library_id IN ({placeholders}) "
                    "AND p.parent_id IS NULL "
                    "AND trim(COALESCE(json_extract(p.payload,'$.officialRating'),''))<>''",
                    base_params,
                )
        else:
            if music_albums:
                rows = self._music_release_rows(allowed)
            else:
                rows = self.db.execute(
                    "SELECT id,library_id,parent_id,entity_type,relative_path,season_number,"
                    "episode_number,episode_end_number,created_at,updated_at "
                    "FROM library_entities WHERE library_id IN ("
                    + placeholders
                    + ") AND parent_id IS NULL",
                    library_ids,
                )
            for row in rows:
                metadata = self.metadata(user_id, row[0], language)["metadata"]
                genres = metadata.get("genres") or metadata.get("tags") or []
                genre_rows.extend(
                    (normalize_search_text(value), value.strip())
                    for value in genres
                    if isinstance(value, str) and value.strip()
                )
                rating = str(metadata.get("officialRating") or "").strip()
                if rating:
                    rating_rows.append((rating,))
                for field in ("artists", "contributingArtists"):
                    values = metadata.get(field) or []
                    if not isinstance(values, list):
                        values = [values]
                    for value in values:
                        name = value.get("name") if isinstance(value, dict) else value
                        if isinstance(name, str) and name.strip():
                            artist_rows.append((name.strip(),))
                album_artist = metadata.get("albumArtist")
                if isinstance(album_artist, str) and album_artist.strip():
                    artist_rows.append((album_artist.strip(),))
                    album_artist_rows.append((album_artist.strip(),))
                album_types = metadata.get("albumSecondaryTypes") or []
                if isinstance(album_types, str):
                    album_types = [album_types]
                album_type = metadata.get("albumType")
                if isinstance(album_type, str) and album_type.strip():
                    album_type_rows.append((album_type.strip(),))
                album_type_rows.extend(
                    (value.strip(),)
                    for value in album_types
                    if isinstance(value, str) and value.strip()
                )

        genres_by_key: dict[str, str] = {}
        for key, name in genre_rows:
            label = str(name or "").strip()
            normalized = normalize_search_text(label)
            if label and normalized:
                genres_by_key.setdefault(normalized, label)
        ratings_by_key: dict[str, str] = {}
        for (value,) in rating_rows:
            label = str(value or "").strip()
            if label:
                ratings_by_key.setdefault(catalog_label_key(label), label)
        artists_by_key: dict[str, str] = {}
        for (value,) in artist_rows:
            label = str(value or "").strip()
            if label:
                artists_by_key.setdefault(catalog_label_key(label), label)
        album_artists_by_key: dict[str, str] = {}
        for (value,) in album_artist_rows:
            label = str(value or "").strip()
            if label:
                album_artists_by_key.setdefault(catalog_label_key(label), label)
        album_types_by_key: dict[str, str] = {}
        for (value,) in album_type_rows:
            label = str(value or "").strip()
            if label:
                album_types_by_key.setdefault(catalog_label_key(label), label)
        return {
            "genres": sorted(genres_by_key.values(), key=str.casefold),
            "officialRatings": sorted(ratings_by_key.values(), key=str.casefold),
            "artists": sorted(artists_by_key.values(), key=str.casefold),
            "albumArtists": sorted(album_artists_by_key.values(), key=str.casefold),
            "albumTypes": sorted(album_types_by_key.values(), key=str.casefold),
        }

    def _list_items_read_model(
        self,
        user_id: str,
        library: dict,
        language: str,
        *,
        parent_id: str | None,
        page: int,
        page_size: int,
        sort_by: str | None,
        sort_order: str,
        genre_keys: list[str],
        rating_keys: list[str],
        genre_values: list[str],
        year_from: int | None,
        year_to: int | None,
        watch_state: str | None,
        favorites_only: bool,
        artist_keys: list[str],
        album_artist_keys: list[str],
        album_type_keys: list[str],
    ) -> dict:
        library_id = library["id"]
        offset = max(0, page - 1) * page_size
        filter_clause, filter_params = self._catalog_filter_clause(
            genre_keys,
            rating_keys,
            user_id=user_id,
            genre_values=genre_values,
            year_from=year_from,
            year_to=year_to,
            watch_state=watch_state,
            favorites_only=favorites_only,
            artist_keys=artist_keys,
            album_artist_keys=album_artist_keys,
            album_type_keys=album_type_keys,
        )
        where_clause = (
            "WHERE p.locale=? AND p.library_id=? AND p.parent_id IS ?" + filter_clause
        )
        base_params: list[object] = [
            language,
            library_id,
            parent_id,
            *filter_params,
        ]
        count_rows = self.db.execute(
            "SELECT COUNT(*) FROM catalog_item_projection p " + where_clause,
            base_params,
        )
        total = int(count_rows[0][0] or 0) if count_rows else 0
        direction = "DESC" if sort_order.lower() == "descending" else "ASC"
        index_tie_direction = "ASC" if direction == "DESC" else "DESC"
        params: list[object] = [language, library_id, parent_id]
        if sort_by in {"added", "lastAdded"}:
            order_column = (
                "s.added_sort_ns" if sort_by == "added" else "s.last_added_sort_ns"
            )
            select_dates = "s.added_sort_ns,s.last_added_sort_ns"
            if library["type"] == "collection" and self._has_table(
                "catalog_collection_summary"
            ):
                scope = sorted(self.allowed_libraries(user_id))
                scope_placeholders = ",".join("?" for _ in scope)
                select_dates = (
                    f"COALESCE((SELECT MIN(c.added_sort_ns) FROM catalog_collection_summary c WHERE c.collection_entity_id=e.id AND c.source_library_id IN ({scope_placeholders})),s.added_sort_ns),"
                    f"COALESCE((SELECT MAX(c.last_added_sort_ns) FROM catalog_collection_summary c WHERE c.collection_entity_id=e.id AND c.source_library_id IN ({scope_placeholders})),s.last_added_sort_ns)"
                )
                order_column = "sort_added" if sort_by == "added" else "sort_last"
            order = f"{order_column} {direction},e.id {index_tie_direction}"
            query = (
                "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,"
                "e.episode_number,e.episode_end_number,e.created_at,e.updated_at,"
                + select_dates
                + " "
                "FROM catalog_item_projection p JOIN library_entities e ON e.id=p.entity_id "
                "LEFT JOIN catalog_entity_summary s ON s.entity_id=e.id "
                "AND s.library_id=p.library_id AND s.parent_id IS p.parent_id "
                + where_clause
                + " ORDER BY "
                + order
                + " LIMIT ? OFFSET ?"
            )
            if library["type"] == "collection" and self._has_table(
                "catalog_collection_summary"
            ):
                # The computed date aliases are used only for ordering; SQLite
                # permits the equivalent expressions in the SELECT and ORDER BY.
                order = (
                    "(SELECT MIN(c.added_sort_ns) FROM catalog_collection_summary c WHERE c.collection_entity_id=e.id AND c.source_library_id IN ("
                    + scope_placeholders
                    + "))"
                    if sort_by == "added"
                    else "(SELECT MAX(c.last_added_sort_ns) FROM catalog_collection_summary c WHERE c.collection_entity_id=e.id AND c.source_library_id IN ("
                    + scope_placeholders
                    + "))"
                )
                query = query.replace(
                    "ORDER BY sort_added", "ORDER BY " + order
                ).replace("ORDER BY sort_last", "ORDER BY " + order)
                params = [
                    *scope,
                    *scope,
                    language,
                    library_id,
                    parent_id,
                    *filter_params,
                    *scope,
                    page_size,
                    offset,
                ]
            else:
                params = [
                    language,
                    library_id,
                    parent_id,
                    *filter_params,
                    page_size,
                    offset,
                ]
        elif sort_by in {"rating", "title", "release", "runtime"} or sort_by is None:
            projection_order = {
                "rating": "p.rating_sort",
                "title": "p.title_sort",
                "release": "p.release_sort",
                "runtime": "p.runtime_sort",
            }.get(sort_by, "p.title_sort")
            if parent_id:
                parent_row = self._entity_row(parent_id)
                if (
                    parent_row
                    and parent_row[3] in {"series", "season"}
                    and sort_by is None
                ):
                    projection_order = (
                        "e.season_number IS NOT NULL,e.season_number,e.episode_number IS NOT NULL,"
                        "e.episode_number,e.relative_path COLLATE NOCASE,e.id"
                    )
            if projection_order.startswith("p.") and projection_order != "p.title_sort":
                projection_order = (
                    f"{projection_order} {direction},p.title_sort {index_tie_direction}"
                )
                projection_tie_direction = index_tie_direction
            else:
                projection_order = f"{projection_order} {direction}"
                projection_tie_direction = (
                    direction
                    if projection_order.startswith("p.title_sort")
                    else index_tie_direction
                )
            query = (
                "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,"
                "e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
                "FROM catalog_item_projection p JOIN library_entities e ON e.id=p.entity_id "
                + where_clause
                + " ORDER BY "
                + projection_order
                + ",p.entity_id "
                + projection_tie_direction
                + " LIMIT ? OFFSET ?"
            )
            params = [*base_params, page_size, offset]
        else:
            query = (
                "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,"
                "e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
                "FROM catalog_item_projection p JOIN library_entities e ON e.id=p.entity_id "
                + where_clause
                + " ORDER BY e.relative_path COLLATE NOCASE,e.id LIMIT ? OFFSET ?"
            )
            params = [*base_params, page_size, offset]
        rows = self.db.execute(query, params)
        dates: dict[str, dict] = {}
        ids = [row[0] for row in rows]
        if ids:
            date_placeholders = ",".join("?" for _ in ids)
            date_rows = self.db.execute(
                f"SELECT e.id,e.created_at,s.added_sort_ns,s.last_added_sort_ns FROM library_entities e JOIN catalog_entity_summary s ON s.entity_id=e.id WHERE e.id IN ({date_placeholders})",
                ids,
            )
            dates = {
                row[0]: {
                    "addedAt": _date_from_ns(row[2]) or row[1],
                    "lastAddedAt": _date_from_ns(row[3]) or row[1],
                }
                for row in date_rows
            }
        values = self._hydrate_rows(
            user_id, [row[:10] for row in rows], language, dates
        )
        if self._context(user_id):
            self._context(user_id).timings.setdefault("candidate_selection", 0.0)
        return {"items": values, "page": page, "pageSize": page_size, "total": total}

    def _projected_music_metadata(
        self, user_id: str, entity_id: str, language: str
    ) -> dict | None:
        context = self._context(user_id)
        if context is None:
            return None
        language = normalize_metadata_locale(language)
        value = context.projected_metadata.get((entity_id, language))
        if not (
            isinstance(value, dict)
            and isinstance(value.get("images"), dict)
            and value.get("_catalogItemProjectionSchema")
            == CATALOG_ITEM_PROJECTION_SCHEMA
            and not any(
                is_language_code_placeholder(value.get(field))
                for field in ("overview", "description")
            )
        ):
            return None
        return _sanitize_projected_lastfm(value)

    def _music_artist_credit_name_source(self) -> tuple[str, str]:
        cache = self._has_table("metadata_cache")
        title = (
            "CASE WHEN json_valid(local.payload) "
            "THEN CASE WHEN json_type(local.payload,'$.title')='text' "
            "THEN json_extract(local.payload,'$.title') END END"
            if cache
            else "NULL"
        )
        join = (
            " LEFT JOIN metadata_cache local ON local.provider='local' "
            "AND local.entity_type='artist' AND local.provider_id=artist.id AND local.locale=''"
            if cache
            else ""
        )
        return f"COALESCE({title},artist.relative_path)", join

    def _music_artist_link_ids(
        self, user_id: str, library_id: str
    ) -> tuple[dict[str, str], dict[str, str | None]]:
        context = self._context(user_id)
        if context is not None and library_id in context.music_artist_links:
            return context.music_artist_links[library_id]
        name_expression, join = self._music_artist_credit_name_source()
        rows = self.db.execute(
            f"SELECT artist.id,{name_expression},identity.provider_id "
            "FROM library_entities artist LEFT JOIN entity_provider_ids identity "
            "ON identity.entity_id=artist.id AND identity.provider='musicbrainz' "
            "AND identity.identifier_type='artist'"
            + join
            + " WHERE artist.library_id=? AND artist.entity_type='artist' ORDER BY artist.id",
            (library_id,),
        )
        ids = {artist_id: artist_id for artist_id, _, _ in rows}
        names: dict[str, str | None] = {}
        for artist_id, name, provider_id in rows:
            if provider_id:
                ids.setdefault(provider_id, artist_id)
            if name:
                key = name.strip().casefold()
                if names.setdefault(key, artist_id) != artist_id:
                    names[key] = None
        if context is not None:
            context.music_artist_links[library_id] = ids, names
        return ids, names

    def _catalog_music_artist_credits(
        self, user_id: str, library_id: str, metadata: dict, *, resolve: bool = True
    ) -> list[dict]:
        from app.library import LibraryScanner

        credits = LibraryScanner._music_document_credits(metadata)
        if resolve and credits:
            self._link_music_artist_credits(
                credits, *self._music_artist_link_ids(user_id, library_id)
            )
        return credits

    @staticmethod
    def _link_music_artist_credits(
        credits: list[dict], ids: dict[str, str], names: dict[str, str | None]
    ) -> None:
        for credit in credits:
            source_id = credit.pop("id", None)
            artist_id = (
                ids.get(source_id)
                if source_id
                else names.get(catalog_label_key(credit["name"]))
            )
            if artist_id:
                credit["id"] = artist_id

    def _link_music_album_page_credits(
        self, library_id: str, credits: list[dict]
    ) -> None:
        source_ids = {credit["id"] for credit in credits if credit.get("id")}
        name_keys = {
            catalog_label_key(credit["name"])
            for credit in credits
            if not credit.get("id")
        }
        ids: dict[str, str] = {}
        if source_ids:
            # Local IDs win; duplicate provider IDs choose the lowest local ID.
            requested = json.dumps(sorted(source_ids))
            ids.update(
                self.db.execute(
                    "SELECT artist.id,artist.id FROM library_entities artist "
                    "WHERE artist.library_id=? AND artist.entity_type='artist' "
                    "AND artist.id IN (SELECT value FROM json_each(?))",
                    (library_id, requested),
                )
            )
            if missing_ids := source_ids.difference(ids):
                ids.update(
                    self.db.execute(
                        "SELECT identity.provider_id,MIN(artist.id) "
                        "FROM entity_provider_ids identity "
                        "JOIN library_entities artist ON artist.id=identity.entity_id "
                        "WHERE identity.provider='musicbrainz' AND identity.identifier_type='artist' "
                        "AND identity.provider_id IN (SELECT value FROM json_each(?)) "
                        "AND artist.library_id=? AND artist.entity_type='artist' "
                        "GROUP BY identity.provider_id",
                        (json.dumps(sorted(missing_ids)), library_id),
                    )
                )
        names: dict[str, str | None] = {}
        if name_keys:
            # Match artist detail: a pathless artist can have a local metadata
            # label, and shared labels must never pick one of several artists.
            name_expression, join = self._music_artist_credit_name_source()
            label_key = f"catalog_label_key({name_expression})"
            names.update(
                self.db.execute(
                    f"SELECT {label_key},CASE WHEN COUNT(*)=1 THEN MIN(artist.id) END "
                    f"FROM library_entities artist{join} "
                    "WHERE artist.library_id=? AND artist.entity_type='artist' "
                    f"AND {label_key} IN (SELECT value FROM json_each(?)) "
                    f"GROUP BY {label_key}",
                    (library_id, json.dumps(sorted(name_keys))),
                )
            )
        self._link_music_artist_credits(credits, ids, names)

    def _serialize(
        self,
        user_id: str,
        row,
        metadata: dict,
        children: list[str] | None = None,
        dates: dict | None = None,
        series_name: str | None = None,
        language: str | None = None,
        include_track_release_metadata: bool = True,
        *,
        resolve_artist_credits: bool = True,
    ) -> dict:
        season_id = row[2] if row[3] == "episode" else None
        series_id = row[2] if row[3] == "season" else None
        if season_id:
            parent = self._entity_row(season_id)
            series_id = parent[2] if parent else None
        series_primary_image = (
            self._series_primary_image(user_id, series_id, language)
            if row[3] == "episode" and series_id and language
            else None
        )
        series_production_year = (
            self._metadata_year(self._series_metadata(user_id, series_id, language))
            if row[3] == "episode" and series_id and language
            else None
        )
        if row[3] == "track" and row[2] and language and include_track_release_metadata:
            release_row = self._entity_row(row[2])
            if release_row and release_row[3] == "release":
                release_metadata = self.metadata(user_id, row[2], language)["metadata"]
                metadata = dict(metadata)
                track_images = metadata.get("images")
                release_images = release_metadata.get("images")
                if isinstance(release_images, dict) and isinstance(track_images, dict):
                    merged_images = dict(release_images)
                    merged_images.update(track_images)
                    metadata = {**metadata, "images": merged_images}
                elif isinstance(release_images, dict) and not track_images:
                    metadata = {**metadata, "images": dict(release_images)}
                for field in (
                    "album",
                    "albumArtist",
                    "albumType",
                    "albumSecondaryTypes",
                    "label",
                    "releaseDate",
                ):
                    if not metadata.get(field) and release_metadata.get(field):
                        metadata[field] = release_metadata[field]
        if row[3] == "track" and metadata.get("title"):
            clean_title = clean_music_title(metadata.get("title"))
            if clean_title != metadata.get("title"):
                metadata = dict(metadata)
                metadata["title"] = clean_title
                tracks = metadata.get("tracks")
                if isinstance(tracks, list):
                    metadata["tracks"] = [
                        {
                            **track,
                            "title": clean_music_title(track.get("title")),
                        }
                        if isinstance(track, dict) and track.get("title")
                        else track
                        for track in tracks
                    ]
        user_state = (
            self._leaf_state(user_id, row[0])
            if row[3] in {"movie", "episode", "track"}
            else self._state(user_id, row[0])
        )
        if row[3] not in {"movie", "series", "artist"}:
            user_state.pop("following", None)
        disc_number = None
        track_number = None
        duration_seconds = None
        album_id = None
        artist_id = None
        if row[3] == "track":
            disc_number, track_number, duration_seconds = self._audio_fields(row[0])
            album_id = row[2]
            album_row = self._entity_row(album_id) if album_id else None
            artist_id = (
                album_row[2] if album_row and album_row[3] == "release" else None
            )
            if duration_seconds and not user_state.get("durationSeconds"):
                user_state["durationSeconds"] = duration_seconds
        elif row[3] == "release":
            album_id = row[0]
            artist_id = row[2]
        value = {
            "id": row[0],
            "libraryId": row[1],
            "parentId": row[2],
            "type": row[3],
            "seriesId": series_id,
            "seriesName": series_name,
            "seriesProductionYear": series_production_year,
            "seriesPrimaryImage": series_primary_image,
            "seasonId": season_id,
            "name": metadata.get("title") or Path(row[4] or "").stem or row[3].title(),
            "seasonNumber": row[5],
            "episodeNumber": row[6],
            "episodeEndNumber": row[7],
            "dateAdded": (dates or {}).get("addedAt", row[8]),
            "addedAt": (dates or {}).get("addedAt", row[8]),
            "lastAddedAt": (dates or {}).get("lastAddedAt", row[8]),
            "updatedAt": row[9],
            "metadata": metadata,
            "userState": user_state,
            "childIds": children or [],
        }
        if row[3] == "track":
            value.update(
                {
                    "albumId": album_id,
                    "artistId": artist_id,
                    "discNumber": disc_number,
                    "trackNumber": track_number,
                    "durationSeconds": duration_seconds,
                }
            )
        elif row[3] == "release":
            value.update({"albumId": album_id, "artistId": artist_id})
        if row[3] == "artist":
            identity = self._artist_follow_identity(user_id, row[0])
            if identity is not None and self._consistent_artist_presentation(
                metadata, identity["musicBrainzId"]
            ):
                value["artistFollowIdentity"] = identity
        if row[3] in {"release", "track"}:
            value["artistCredits"] = self._catalog_music_artist_credits(
                user_id, row[1], metadata, resolve=resolve_artist_credits
            )
        if row[3] == "collection":
            value["collectionYearRange"] = self._collection_year_range(
                user_id, row[0], language
            )
        return value

    def _collection_year_range(
        self, user_id: str, collection_id: str, language: str | None
    ) -> str | None:
        if not language or not self._has_table("collection_members"):
            return None

        language = normalize_metadata_locale(language)
        context = self._context(user_id)
        key = (collection_id, language)
        if context and language in context.collection_year_ranges_loaded:
            return context.collection_year_ranges.get(key)
        if context and key in context.collection_year_ranges:
            return context.collection_year_ranges[key]

        allowed = sorted(self.allowed_libraries(user_id))
        if not allowed:
            if context:
                context.collection_year_ranges[key] = None
            return None

        library_placeholders = ",".join("?" for _ in allowed)
        collection_filter = ""
        collection_params: list[str] = []
        if context is None:
            collection_filter = " AND member.collection_entity_id=?"
            collection_params = [collection_id]

        ranges: dict[str, list[int]] = {}
        collection_ids: set[str] = set()
        if self._read_model_ready() and self._has_table("catalog_item_projection"):
            rows = self.db.execute(
                "SELECT member.collection_entity_id,projection.payload "
                "FROM collection_members member "
                "JOIN library_entities collection ON collection.id=member.collection_entity_id "
                "JOIN library_entities source ON source.id=member.source_entity_id "
                "LEFT JOIN catalog_item_projection projection "
                "ON projection.entity_id=source.id AND projection.locale=? "
                f"WHERE collection.library_id IN ({library_placeholders}) "
                f"AND source.library_id IN ({library_placeholders})"
                + collection_filter,
                [language, *allowed, *allowed, *collection_params],
            )
            for member_collection_id, payload in rows:
                collection_ids.add(member_collection_id)
                if not payload:
                    continue
                try:
                    metadata = json.loads(payload)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                year = self._metadata_year(
                    metadata if isinstance(metadata, dict) else None
                )
                if year is not None:
                    ranges.setdefault(member_collection_id, []).append(year)
        else:
            rows = self.db.execute(
                "SELECT member.collection_entity_id,source.id "
                "FROM collection_members member "
                "JOIN library_entities collection ON collection.id=member.collection_entity_id "
                "JOIN library_entities source ON source.id=member.source_entity_id "
                f"WHERE collection.library_id IN ({library_placeholders}) "
                f"AND source.library_id IN ({library_placeholders})"
                + collection_filter,
                [*allowed, *allowed, *collection_params],
            )
            for member_collection_id, source_id in rows:
                collection_ids.add(member_collection_id)
                try:
                    metadata = self.metadata(user_id, source_id, language)["metadata"]
                except HTTPException as error:
                    if error.status_code != 404:
                        raise
                    continue
                year = self._metadata_year(metadata)
                if year is not None:
                    ranges.setdefault(member_collection_id, []).append(year)

        values = {
            member_collection_id: (
                str(min(years))
                if len(set(years)) == 1
                else f"{min(years)}-{max(years)}"
            )
            for member_collection_id, years in ranges.items()
            if years
        }
        values.update(
            {
                member_collection_id: None
                for member_collection_id in collection_ids
                if member_collection_id not in values
            }
        )
        if context:
            context.collection_year_ranges.update(
                {
                    (member_collection_id, language): value
                    for member_collection_id, value in values.items()
                }
            )
            context.collection_year_ranges_loaded.add(language)
            return context.collection_year_ranges.get(key)
        return values.get(collection_id)

    def _series_primary_image(
        self, user_id: str, series_id: str, language: str
    ) -> dict | None:
        context = self._context(user_id)
        key = (series_id, language)
        if context and key in context.series_primary_images:
            return context.series_primary_images[key]
        series = self._series_metadata(user_id, series_id, language) or {}
        images = series.get("images")
        primary = images.get("Primary") if isinstance(images, dict) else None
        value = primary if isinstance(primary, dict) else None
        if context:
            context.series_primary_images[key] = value
        return value

    def _series_metadata(
        self, user_id: str, series_id: str, language: str
    ) -> dict | None:
        context = self._context(user_id)
        key = (series_id, language)
        if context and key in context.series_metadata:
            return context.series_metadata[key]
        try:
            value = self.metadata(user_id, series_id, language)["metadata"]
        except HTTPException as error:
            if error.status_code != 404:
                raise
            value = None
        if context:
            context.series_metadata[key] = value
        return value

    @staticmethod
    def _metadata_year(metadata: dict | None) -> int | None:
        for value in ((metadata or {}).get("year"), (metadata or {}).get("date")):
            candidate = str(value or "")[:4]
            if len(candidate) == 4 and candidate.isdigit():
                return int(candidate)
        return None

    def _date_values(
        self,
        library_id: str,
        allowed_library_ids: set[str] | None = None,
        root_ids: set[str] | None = None,
    ) -> dict[str, dict[str, str]]:
        """Return filesystem-derived Added and Last added values per entity."""
        scope = allowed_library_ids or {library_id}
        context = self._read_context.get()
        scope_key = frozenset(scope)
        requested_root_ids = None if root_ids is None else set(root_ids)
        cache_key = (
            scope_key,
            None if requested_root_ids is None else frozenset(requested_root_ids),
        )
        if context and cache_key in context.date_values:
            return context.date_values[cache_key]

        cached_roots: dict[str, dict[str, str]] = {}
        if context and requested_root_ids is not None:
            cached_roots = {
                root_id: context.date_root_values[(scope_key, root_id)]
                for root_id in requested_root_ids
                if (scope_key, root_id) in context.date_root_values
            }
            requested_root_ids -= set(cached_roots)
            if not requested_root_ids:
                context.date_values[cache_key] = cached_roots
                return cached_roots

        if self._read_model_ready():

            def resolve_indexed() -> dict[str, dict[str, str]]:
                placeholders = ",".join("?" for _ in scope)
                params: list[object] = []
                collection_dates = "s.added_sort_ns,s.last_added_sort_ns"
                if self._has_table("catalog_collection_summary"):
                    collection_dates = (
                        "CASE WHEN e.entity_type='collection' THEN COALESCE("
                        f"(SELECT MIN(c.added_sort_ns) FROM catalog_collection_summary c WHERE c.collection_entity_id=e.id AND c.source_library_id IN ({placeholders})),"
                        "s.added_sort_ns) ELSE s.added_sort_ns END,"
                        "CASE WHEN e.entity_type='collection' THEN COALESCE("
                        f"(SELECT MAX(c.last_added_sort_ns) FROM catalog_collection_summary c WHERE c.collection_entity_id=e.id AND c.source_library_id IN ({placeholders})),"
                        "s.last_added_sort_ns) ELSE s.last_added_sort_ns END"
                    )
                    params.extend(scope)
                    params.extend(scope)
                params.extend(scope)
                root_filter = ""
                if requested_root_ids is not None:
                    if not requested_root_ids:
                        return {}
                    root_params = sorted(requested_root_ids)
                    root_filter = f" AND e.id IN ({','.join('?' for _ in root_params)})"
                    params.extend(root_params)
                rows = self.db.execute(
                    "SELECT e.id,e.created_at,e.library_id," + collection_dates + " "
                    "FROM library_entities e JOIN catalog_entity_summary s ON s.entity_id=e.id "
                    f"WHERE e.library_id IN ({placeholders}){root_filter}",
                    params,
                )
                scan_rows = self.db.execute(
                    f"SELECT id,scan_state FROM libraries WHERE id IN ({placeholders})",
                    list(scope),
                )
                if context:
                    context.date_requested_roots += len(rows)
                    context.date_rollup_hits += len(rows)
                    context.date_scan_states.update(row[1] for row in scan_rows)
                values = {
                    row[0]: {
                        "addedAt": _date_from_ns(row[3]) or row[1] or "",
                        "lastAddedAt": _date_from_ns(row[4]) or row[1] or "",
                    }
                    for row in rows
                }
                if context:
                    context.date_values[cache_key] = values
                    if requested_root_ids is not None:
                        context.date_root_values.update(
                            {
                                (scope_key, entity_id): value
                                for entity_id, value in values.items()
                            }
                        )
                return values

            values = (
                context.measure("date_values", resolve_indexed)
                if context
                else resolve_indexed()
            )
            return values

        def resolve() -> dict[str, dict[str, str]]:
            placeholders = ",".join("?" for _ in scope)
            if requested_root_ids is not None and not requested_root_ids:
                return {}
            requested_params = sorted(requested_root_ids or ())
            root_filter = (
                f" AND id IN ({','.join('?' for _ in requested_params)})"
                if requested_root_ids is not None
                else ""
            )
            rows = self.db.execute(
                f"SELECT id,library_id,parent_id,entity_type,created_at "
                f"FROM library_entities WHERE library_id IN ({placeholders})"
                f"{root_filter}",
                [*scope, *requested_params],
            )
            entities = {row[0]: row for row in rows}
            if not entities:
                return {}

            scan_states = {
                row[0]: row[1]
                for row in self.db.execute(
                    f"SELECT id,scan_state FROM libraries WHERE id IN ({placeholders})",
                    list(scope),
                )
            }
            projection_states: dict[str, str | None] = {}
            if self._has_table("catalog_projection_status"):
                projection_states = {
                    row[0]: row[1]
                    for row in self.db.execute(
                        f"SELECT library_id,state FROM catalog_projection_status "
                        f"WHERE library_id IN ({placeholders})",
                        list(scope),
                    )
                }
            if context:
                context.date_requested_roots += len(entities)
                context.date_scan_states.update(
                    scan_states.get(row[1], "unknown") for row in entities.values()
                )

            requested_ids = set(entities)
            rollup_values: dict[str, tuple[int | None, int | None]] = {}
            if self._has_table("catalog_entity_rollups"):
                rollup_query = (
                    f"SELECT entity_id,added_ns,last_added_ns,library_id "
                    f"FROM catalog_entity_rollups WHERE library_id IN ({placeholders})"
                )
                rollup_params: list[str] = list(scope)
                if requested_root_ids is not None:
                    rollup_query += (
                        f" AND entity_id IN ({','.join('?' for _ in requested_params)})"
                    )
                    rollup_params.extend(requested_params)
                for (
                    entity_id,
                    added_ns,
                    last_added_ns,
                    rollup_library_id,
                ) in self.db.execute(rollup_query, rollup_params):
                    projection_ready = projection_states.get(rollup_library_id)
                    if scan_states.get(
                        rollup_library_id
                    ) == "scanning" or projection_ready not in (None, "ready"):
                        continue
                    if entity_id in requested_ids:
                        rollup_values[entity_id] = (added_ns, last_added_ns)

            if requested_root_ids is None:
                if len(rollup_values) == len(requested_ids):
                    compute_ids: set[str] = set()
                else:
                    rollup_values = {}
                    compute_ids = requested_ids
            else:
                compute_ids = requested_ids - set(rollup_values)

            values = {
                entity_id: {
                    "addedAt": _date_from_ns(date_values[0])
                    or entities[entity_id][4]
                    or "",
                    "lastAddedAt": _date_from_ns(date_values[1])
                    or entities[entity_id][4]
                    or "",
                }
                for entity_id, date_values in rollup_values.items()
            }
            if context:
                context.date_rollup_hits += len(rollup_values)
                context.date_fallback_roots += len(compute_ids)

            if not compute_ids:
                return values
            if not self._has_table("media_files"):
                for entity_id in compute_ids:
                    fallback = entities[entity_id][4] or ""
                    values[entity_id] = {"addedAt": fallback, "lastAddedAt": fallback}
                return values

            direct_ids = {
                entity_id
                for entity_id in compute_ids
                if entities[entity_id][3] in {"movie", "episode", "track", "release"}
            }
            if direct_ids:
                direct_placeholders = ",".join("?" for _ in direct_ids)
                direct_rows = self.db.execute(
                    "SELECT entity_id,MIN(modified_ns),MAX(modified_ns) "
                    "FROM media_files WHERE role='media' "
                    f"AND entity_id IN ({direct_placeholders}) GROUP BY entity_id",
                    sorted(direct_ids),
                )
                for entity_id, added_ns, last_added_ns in direct_rows:
                    fallback = entities[entity_id][4] or ""
                    values[entity_id] = {
                        "addedAt": _date_from_ns(added_ns) or fallback,
                        "lastAddedAt": _date_from_ns(last_added_ns) or fallback,
                    }
                for entity_id in direct_ids:
                    values.setdefault(
                        entity_id,
                        {
                            "addedAt": entities[entity_id][4] or "",
                            "lastAddedAt": entities[entity_id][4] or "",
                        },
                    )
                compute_ids -= direct_ids
            if not compute_ids:
                return values

            collection_recursive = ""
            collection_params: list[str] = []
            if self._has_table("collection_members"):
                collection_placeholders = ",".join("?" for _ in scope)
                collection_recursive = f"""
                    UNION
                    SELECT entity_tree.root_id, member.source_entity_id
                    FROM entity_tree
                    CROSS JOIN collection_members member
                    JOIN library_entities source
                      ON source.id = member.source_entity_id
                    WHERE member.collection_entity_id = entity_tree.entity_id
                      AND source.library_id IN ({collection_placeholders})
                """
                collection_params = list(scope)
            compute_filter = ""
            compute_params: list[str] = []
            if requested_root_ids is not None:
                compute_params = sorted(compute_ids)
                compute_filter = f" AND id IN ({','.join('?' for _ in compute_params)})"
            date_rows = self.db.execute(
                f"""
                WITH RECURSIVE entity_tree(root_id, entity_id) AS (
                    SELECT id, id
                    FROM library_entities
                    WHERE library_id IN ({placeholders}){compute_filter}
                    UNION
                    SELECT entity_tree.root_id, child.id
                    FROM entity_tree
                    CROSS JOIN library_entities child
                    WHERE child.parent_id = entity_tree.entity_id
                      AND child.library_id IN ({placeholders})
                    {collection_recursive}
                )
                SELECT entity_tree.root_id,
                       MIN(media_files.modified_ns),
                       MAX(media_files.modified_ns)
                FROM entity_tree
                LEFT JOIN media_files
                  ON media_files.entity_id = entity_tree.entity_id
                 AND media_files.role = 'media'
                 AND media_files.modified_ns IS NOT NULL
                GROUP BY entity_tree.root_id
                """,
                [*scope, *compute_params, *scope, *collection_params],
            )
            for entity_id, added_ns, last_added_ns in date_rows:
                fallback = entities[entity_id][4] or ""
                values[entity_id] = {
                    "addedAt": _date_from_ns(added_ns) or fallback,
                    "lastAddedAt": _date_from_ns(last_added_ns) or fallback,
                }
            for entity_id in compute_ids:
                values.setdefault(
                    entity_id,
                    {
                        "addedAt": entities[entity_id][4] or "",
                        "lastAddedAt": entities[entity_id][4] or "",
                    },
                )
            return values

        values = context.measure("date_values", resolve) if context else resolve()
        values = {**cached_roots, **values}
        if context:
            context.date_values[cache_key] = values
            if requested_root_ids is not None:
                context.date_root_values.update(
                    {(scope_key, root_id): value for root_id, value in values.items()}
                )
        return values

    def _music_release_rows(self, library_ids: set[str]) -> list[tuple]:
        if not library_ids:
            return []
        placeholders = ",".join("?" for _ in library_ids)
        playable = (
            "EXISTS (SELECT 1 FROM library_entities track "
            "JOIN media_files media ON media.entity_id=track.id AND media.role='media' "
            "WHERE track.parent_id=release.id AND track.entity_type='track')"
            if self._has_table("media_files")
            else "EXISTS (SELECT 1 FROM library_entities track WHERE track.parent_id=release.id AND track.entity_type='track')"
        )
        return self.db.execute(
            "SELECT release.id,release.library_id,release.parent_id,release.entity_type,"
            "release.relative_path,release.season_number,release.episode_number,"
            "release.episode_end_number,release.created_at,release.updated_at "
            "FROM library_entities release "
            "JOIN library_entities artist ON artist.id=release.parent_id "
            f"WHERE release.library_id IN ({placeholders}) "
            "AND release.entity_type='release' AND artist.entity_type='artist' "
            f"AND {playable}",
            sorted(library_ids),
        )

    def _music_track_rows(self, release_id: str) -> list[tuple]:
        playable = (
            " AND EXISTS (SELECT 1 FROM media_files media "
            "WHERE media.entity_id=track.id AND media.role='media')"
            if self._has_table("media_files")
            else ""
        )
        rows = self.db.execute(
            "SELECT track.id,track.library_id,track.parent_id,track.entity_type,"
            "track.relative_path,track.season_number,track.episode_number,"
            "track.episode_end_number,track.created_at,track.updated_at "
            "FROM library_entities track "
            "WHERE track.parent_id=? AND track.entity_type='track'" + playable,
            (release_id,),
        )

        def track_sort_key(row):
            disc_number, track_number, _duration = self._audio_fields(row[0])
            return (
                disc_number is None,
                disc_number or 0,
                track_number is None,
                track_number or 0,
                str(row[4] or "").casefold(),
                row[0],
            )

        return sorted(
            rows,
            key=track_sort_key,
        )

    def _music_album_page_ready(
        self, library_ids: set[str], language: str | None = None
    ) -> bool:
        if not library_ids:
            return False
        if not self._has_table("catalog_music_album_page") or not self._has_table(
            "catalog_music_album_page_status"
        ):
            return False
        placeholders = ",".join("?" for _ in library_ids)
        rows = self.db.execute(
            "SELECT library_id FROM catalog_music_album_page_status "
            f"WHERE library_id IN ({placeholders}) AND state='ready'",
            sorted(library_ids),
        )
        if {str(row[0]) for row in rows} != library_ids:
            return False
        if language is None:
            return True
        expected = self.db.execute(
            "SELECT COUNT(*) FROM catalog_entity_summary "
            "WHERE entity_type='release' AND parent_id IS NOT NULL "
            "AND playable_leaf_count>0 AND media_file_count>0 "
            f"AND library_id IN ({placeholders}) AND EXISTS ("
            "SELECT 1 FROM library_entities artist "
            "WHERE artist.id=catalog_entity_summary.parent_id AND artist.entity_type='artist')",
            sorted(library_ids),
        )
        actual = self.db.execute(
            "SELECT COUNT(*) FROM catalog_music_album_page "
            f"WHERE locale=? AND library_id IN ({placeholders})",
            [language, *sorted(library_ids)],
        )
        return bool(expected and actual and int(expected[0][0]) == int(actual[0][0]))

    def _music_album_page(
        self,
        user_id: str,
        language: str,
        library_ids: set[str],
        *,
        page: int,
        page_size: int,
        sort_by: str | None,
        sort_order: str,
        genre_keys: list[str] | None = None,
        rating_keys: list[str] | None = None,
        genre_values: list[str] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        watch_state: str | None = None,
        favorites_only: bool = False,
        artist_keys: list[str] | None = None,
        album_artist_keys: list[str] | None = None,
        album_type_keys: list[str] | None = None,
    ) -> dict:
        placeholders = ",".join("?" for _ in library_ids)
        count_rows = self.db.execute(
            "SELECT COUNT(*) FROM catalog_music_album_page "
            f"WHERE locale=? AND library_id IN ({placeholders})",
            [language, *sorted(library_ids)],
        )
        total = int(count_rows[0][0] or 0) if count_rows else 0
        page_language = language
        if total == 0:
            # A locale can be queued for projection while another committed
            # locale still has a complete page. Keep the request bounded and
            # use that committed ordering while the requested locale catches
            # up; hydration below still uses the requested language.
            locale_rows = self.db.execute(
                "SELECT locale,COUNT(*) AS item_count "
                "FROM catalog_music_album_page "
                f"WHERE library_id IN ({placeholders}) "
                "GROUP BY locale ORDER BY CASE WHEN locale=? THEN 0 "
                "WHEN locale='en' THEN 1 ELSE 2 END,locale",
                [*sorted(library_ids), language],
            )
            if locale_rows:
                page_language = str(locale_rows[0][0])
                total = int(locale_rows[0][1] or 0)
        filter_clause, filter_params = self._catalog_filter_clause(
            genre_keys or [],
            rating_keys or [],
            user_id=user_id,
            projection_alias="projection",
            genre_values=genre_values or [],
            year_from=year_from,
            year_to=year_to,
            watch_state=watch_state,
            favorites_only=favorites_only,
            artist_keys=artist_keys or [],
            album_artist_keys=album_artist_keys or [],
            album_type_keys=album_type_keys or [],
        )
        if filter_clause:
            filtered_count_rows = self.db.execute(
                "SELECT COUNT(*) FROM catalog_music_album_page album_page "
                "JOIN catalog_item_projection projection "
                "ON projection.entity_id=album_page.release_id "
                "AND projection.locale=album_page.locale "
                f"WHERE album_page.locale=? AND album_page.library_id IN ({placeholders})"
                + filter_clause,
                [page_language, *sorted(library_ids), *filter_params],
            )
            total = int(filtered_count_rows[0][0] or 0) if filtered_count_rows else 0
        direction = "DESC" if sort_order.casefold() == "descending" else "ASC"
        sort_key = str(sort_by or "title").casefold()
        order_column = (
            "release_sort"
            if sort_key in {"year", "release", "date"}
            else "last_added_sort_ns"
            if sort_key in {"added", "added-date", "dateadded", "lastadded"}
            else "title_sort"
        )
        offset = max(0, page - 1) * page_size
        projection_join = (
            " JOIN catalog_item_projection projection "
            "ON projection.entity_id=album_page.release_id "
            "AND projection.locale=album_page.locale"
            if filter_clause
            else ""
        )
        rows = self.db.execute(
            "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
            "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
            "FROM catalog_music_album_page album_page "
            "JOIN library_entities e ON e.id=album_page.release_id"
            + projection_join
            + f" WHERE album_page.locale=? AND album_page.library_id IN ({placeholders})"
            + filter_clause
            + f" ORDER BY album_page.{order_column} {direction},album_page.title_sort {direction},album_page.release_id {direction} "
            + "LIMIT ? OFFSET ?",
            [page_language, *sorted(library_ids), *filter_params, page_size, offset],
        )
        if not rows:
            return {"items": [], "page": page, "pageSize": page_size, "total": total}

        release_ids = [row[0] for row in rows]
        release_placeholders = ",".join("?" for _ in release_ids)
        try:
            track_rows = self.db.execute(
                "SELECT track.id,track.parent_id FROM library_entities track "
                "WHERE track.parent_id IN ("
                + release_placeholders
                + ") AND track.entity_type='track' "
                "AND EXISTS (SELECT 1 FROM media_files media WHERE media.entity_id=track.id AND media.role='media') "
                "ORDER BY track.parent_id,track.disc_number IS NULL,track.disc_number,"
                "track.track_number IS NULL,track.track_number,track.relative_path COLLATE NOCASE,track.id",
                release_ids,
            )
        except Exception:
            track_rows = self.db.execute(
                "SELECT track.id,track.parent_id FROM library_entities track "
                "WHERE track.parent_id IN ("
                + release_placeholders
                + ") AND track.entity_type='track' "
                "ORDER BY track.parent_id,track.relative_path COLLATE NOCASE,track.id",
                release_ids,
            )
        children: dict[str, list[str]] = {}
        for track_id, parent_id in track_rows:
            children.setdefault(str(parent_id), []).append(str(track_id))

        date_rows = self.db.execute(
            "SELECT c.entity_id,c.added_sort_ns,c.last_added_sort_ns,e.created_at "
            "FROM catalog_entity_summary c JOIN library_entities e ON e.id=c.entity_id "
            "WHERE c.entity_id IN (" + release_placeholders + ")",
            release_ids,
        )
        dates = {
            row[0]: {
                "addedAt": _date_from_ns(row[1]) or row[3],
                "lastAddedAt": _date_from_ns(row[2]) or row[3],
            }
            for row in date_rows
        }
        self._seed_hydration_rows(user_id, [row[:10] for row in rows], language)
        values = [
            self._music_album_value(
                user_id,
                row,
                language,
                dates,
                children.get(row[0], []),
                resolve_artist_credits=False,
            )
            for row in rows
        ]
        credits_by_library: dict[str, list[dict]] = {}
        for row, value in zip(rows, values, strict=True):
            if credits := value.get("artistCredits"):
                credits_by_library.setdefault(row[1], []).extend(credits)
        for library_id, credits in credits_by_library.items():
            self._link_music_album_page_credits(library_id, credits)
        return {"items": values, "page": page, "pageSize": page_size, "total": total}

    def _music_catalog_generation(self, library_id: str) -> int:
        if not self._has_table("catalog_library_summary"):
            return 0
        rows = self.db.execute(
            "SELECT generation FROM catalog_library_summary WHERE library_id=?",
            (library_id,),
        )
        return int(rows[0][0] or 0) if rows else 0

    def _music_album_value(
        self,
        user_id: str,
        row: tuple,
        language: str,
        dates: dict[str, dict] | None = None,
        children: list[str] | None = None,
        *,
        resolve_artist_credits: bool = True,
    ) -> dict:
        return self._serialize(
            user_id,
            row,
            self.metadata(user_id, row[0], language)["metadata"],
            children=children,
            dates=(dates or {}).get(row[0]),
            language=language,
            resolve_artist_credits=resolve_artist_credits,
        )

    @_catalog_read
    def music_albums(
        self,
        user_id: str,
        language: str,
        library_id: str | None = None,
        *,
        page: int = 1,
        page_size: int = 40,
        sort_by: str | None = None,
        sort_order: str = "ascending",
        genres: list[str] | None = None,
        official_ratings: list[str] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        watch_state: str | None = None,
        favorites_only: bool = False,
        artists: list[str] | None = None,
        album_artists: list[str] | None = None,
        album_types: list[str] | None = None,
    ) -> dict:
        genre_keys, rating_keys = _catalog_filter_keys(genres, official_ratings)
        year_from, year_to = _catalog_year_range(year_from, year_to)
        watch_state = _catalog_watch_state(watch_state)
        artist_keys = _catalog_named_filter_keys(artists)
        album_artist_keys = _catalog_named_filter_keys(album_artists)
        album_type_keys = _catalog_named_filter_keys(album_types)
        genre_values = [
            value.strip()
            for value in (genres or [])
            if isinstance(value, str) and value.strip()
        ]
        if library_id is not None:
            library = self.require_library(user_id, library_id)
            if library["type"] != "music":
                raise HTTPException(404, "Music library not found.")
            allowed = {library_id}
        else:
            allowed = {
                library["id"]
                for library in self.libraries(user_id)
                if library["type"] == "music"
            }
        if not allowed:
            return {"items": [], "page": page, "pageSize": page_size, "total": 0}
        # Once the bounded album page index exists, never hydrate the entire
        # release/track tree in a request just because a rebuild is in flight.
        # The page contains the last committed complete view and is repaired by
        # the catalog read-model worker.
        if self._has_table("catalog_music_album_page") and self._has_table(
            "catalog_music_album_page_status"
        ):
            return self._music_album_page(
                user_id,
                language,
                allowed,
                page=page,
                page_size=page_size,
                sort_by=sort_by,
                sort_order=sort_order,
                genre_keys=genre_keys,
                rating_keys=rating_keys,
                genre_values=genre_values,
                year_from=year_from,
                year_to=year_to,
                watch_state=watch_state,
                favorites_only=favorites_only,
                artist_keys=artist_keys,
                album_artist_keys=album_artist_keys,
                album_type_keys=album_type_keys,
            )
        if self._music_album_page_ready(allowed, language):
            return self._music_album_page(
                user_id,
                language,
                allowed,
                page=page,
                page_size=page_size,
                sort_by=sort_by,
                sort_order=sort_order,
                genre_keys=genre_keys,
                rating_keys=rating_keys,
                genre_values=genre_values,
                year_from=year_from,
                year_to=year_to,
                watch_state=watch_state,
                favorites_only=favorites_only,
                artist_keys=artist_keys,
                album_artist_keys=album_artist_keys,
                album_type_keys=album_type_keys,
            )
        rows = self._music_release_rows(allowed)
        row_by_id = {row[0]: row for row in rows}
        if not rows:
            return {"items": [], "page": page, "pageSize": page_size, "total": 0}
        dates = self._date_values(library_id or "", allowed, set(row_by_id))
        track_rows = {
            release_id: self._music_track_rows(release_id) for release_id in row_by_id
        }
        hydration_rows = [
            *rows,
            *[track for tracks in track_rows.values() for track in tracks],
        ]
        self._seed_hydration_rows(user_id, hydration_rows, language)
        self._preload_projected_metadata(
            user_id, [row[0] for row in hydration_rows], language
        )
        values = [
            self._music_album_value(
                user_id,
                row,
                language,
                dates,
                [track[0] for track in track_rows[row[0]]],
            )
            for row in rows
        ]
        if (
            genre_keys
            or rating_keys
            or year_from is not None
            or year_to is not None
            or watch_state
            or favorites_only
            or artist_keys
            or album_artist_keys
            or album_type_keys
        ):
            values = [
                value
                for value in values
                if _catalog_metadata_matches(
                    value.get("metadata") or {},
                    genre_keys,
                    rating_keys,
                    year_from=year_from,
                    year_to=year_to,
                    watch_state=watch_state,
                    favorites_only=favorites_only,
                    user_state=value.get("userState"),
                    artist_keys=artist_keys,
                    album_artist_keys=album_artist_keys,
                    album_type_keys=album_type_keys,
                )
            ]
        sort_key = str(sort_by or "title").casefold()
        if sort_key in {"year", "release", "date"}:
            key = lambda value: (
                str(
                    (value.get("metadata") or {}).get("year")
                    or (value.get("metadata") or {}).get("date")
                    or ""
                ),
                str(value.get("name") or "").casefold(),
                value["id"],
            )
        elif sort_key in {"added", "added-date", "dateadded", "lastadded"}:
            key = lambda value: (
                value.get("lastAddedAt") or value.get("addedAt") or "",
                str(value.get("name") or "").casefold(),
                value["id"],
            )
        else:
            key = lambda value: (
                str(value.get("name") or "").casefold(),
                value["id"],
            )
        values.sort(key=key, reverse=str(sort_order).casefold() == "descending")
        start = max(0, page - 1) * page_size
        return {
            "items": values[start : start + page_size],
            "page": page,
            "pageSize": page_size,
            "total": len(values),
        }

    @_catalog_read
    def music_album_detail(self, user_id: str, release_id: str, language: str) -> dict:
        row = self.require_entity(user_id, release_id)
        if row[3] != "release":
            raise HTTPException(404, "Album not found.")
        artist_row = self._entity_row(row[2]) if row[2] else None
        if artist_row and artist_row[1] not in self.allowed_libraries(user_id):
            raise HTTPException(404, "Album not found.")
        tracks = self._music_track_rows(release_id)
        related_rows = []
        if row[2]:
            related_rows = [
                candidate
                for candidate in self._music_release_rows({row[1]})
                if candidate[0] != release_id and candidate[2] == row[2]
            ]
        all_rows = [row, *tracks, *related_rows]
        if artist_row:
            all_rows.append(artist_row)
        self._seed_hydration_rows(user_id, all_rows, language)
        self._preload_projected_metadata(
            user_id, [value[0] for value in all_rows], language
        )
        dates = self._date_values("", {row[1]}, {value[0] for value in all_rows})
        album = self._music_album_value(
            user_id,
            row,
            language,
            dates,
            [track[0] for track in tracks],
        )
        artist = (
            self._serialize(
                user_id,
                artist_row,
                self.metadata(user_id, artist_row[0], language)["metadata"],
                language=language,
            )
            if artist_row
            else None
        )
        track_values = self._hydrate_rows(user_id, tracks, language, dates)
        related_values = [
            self._music_album_value(
                user_id,
                candidate,
                language,
                dates,
                [track[0] for track in self._music_track_rows(candidate[0])],
            )
            for candidate in related_rows
        ]
        related_values.sort(
            key=lambda value: (str(value.get("name") or "").casefold(), value["id"])
        )
        return {
            "album": album,
            "artist": artist,
            "tracks": track_values,
            "relatedAlbums": related_values,
            "catalogGeneration": self._music_catalog_generation(row[1]),
        }

    def _resolve_music_artist_entity_id(self, user_id: str, artist_id: str) -> str:
        """Accept both catalog artist entity IDs and MusicBrainz credit IDs."""
        if self._entity_row(artist_id) is not None:
            return artist_id
        if not self._has_table("entity_provider_ids"):
            return artist_id
        allowed = sorted(self.allowed_libraries(user_id))
        if not allowed:
            return artist_id
        placeholders = ",".join("?" for _ in allowed)
        rows = self.db.execute(
            "SELECT entity.id FROM entity_provider_ids identity "
            "JOIN library_entities entity ON entity.id=identity.entity_id "
            "WHERE identity.provider='musicbrainz' "
            "AND identity.identifier_type='artist' "
            "AND identity.provider_id=? AND entity.entity_type='artist' "
            f"AND entity.library_id IN ({placeholders}) "
            "ORDER BY entity.library_id,entity.id LIMIT 1",
            [artist_id, *allowed],
        )
        return str(rows[0][0]) if rows else artist_id

    def _music_artist_components(
        self, user_id: str, artist_id: str, include_tracks: bool
    ):
        artist_id = self._resolve_music_artist_entity_id(user_id, artist_id)
        artist_row = self.require_entity(user_id, artist_id)
        if artist_row[3] != "artist":
            raise HTTPException(404, "Artist not found.")
        release_rows = self._music_release_rows({artist_row[1]})
        release_by_id = {row[0]: row for row in release_rows}
        album_rows = [row for row in release_rows if row[2] == artist_id]

        credited_track_ids: set[str] = set()
        appears_release_ids: set[str] = set()
        related_counts: dict[str, int] = {}
        playable_track_filter = (
            "AND EXISTS (SELECT 1 FROM media_files media "
            "WHERE media.entity_id=track.id AND media.role='media')"
            if self._has_table("media_files")
            else ""
        )
        if self._has_table("music_artist_credits"):
            credited_rows = self.db.execute(
                "SELECT DISTINCT track.id,track.parent_id,release.parent_id "
                "FROM music_artist_credits credit "
                "JOIN library_entities track ON track.id=credit.track_id "
                "JOIN library_entities release ON release.id=track.parent_id "
                "WHERE credit.artist_id=? AND track.library_id=? "
                "AND track.entity_type='track' AND release.entity_type='release' "
                + playable_track_filter,
                (artist_id, artist_row[1]),
            )
            for track_id, release_id, release_artist_id in credited_rows:
                credited_track_ids.add(str(track_id))
                if release_artist_id != artist_id:
                    appears_release_ids.add(str(release_id))
            related_rows = self.db.execute(
                "SELECT other.artist_id,COUNT(DISTINCT current.track_id) "
                "FROM music_artist_credits current "
                "JOIN music_artist_credits other "
                "ON other.track_id=current.track_id "
                "JOIN library_entities track ON track.id=current.track_id "
                "JOIN library_entities other_artist ON other_artist.id=other.artist_id "
                "WHERE current.artist_id=? AND other.artist_id<>? "
                "AND track.library_id=? AND track.entity_type='track' "
                + playable_track_filter
                + " "
                "GROUP BY other.artist_id",
                (artist_id, artist_id, artist_row[1]),
            )
            related_counts = {str(row[0]): int(row[1] or 0) for row in related_rows}

        track_rows_by_release = {
            album[0]: self._music_track_rows(album[0]) for album in album_rows
        }
        own_track_rows = [
            track for album in album_rows for track in track_rows_by_release[album[0]]
        ]
        track_by_id = {row[0]: row for row in own_track_rows}
        if include_tracks and credited_track_ids:
            credited_rows = self.db.execute(
                "SELECT track.id,track.library_id,track.parent_id,track.entity_type,"
                "track.relative_path,track.season_number,track.episode_number,"
                "track.episode_end_number,track.created_at,track.updated_at "
                "FROM library_entities track "
                "WHERE track.library_id=? AND track.entity_type='track' "
                "AND track.id IN (%s)" % ",".join("?" for _ in credited_track_ids),
                [artist_row[1], *sorted(credited_track_ids)],
            )
            track_by_id.update({row[0]: row for row in credited_rows})
        track_rows = list(track_by_id.values()) if include_tracks else []
        track_count = (
            len(track_by_id)
            if include_tracks
            else len(set(track_by_id).union(credited_track_ids))
        )
        appears_rows = [
            row
            for release_id, row in release_by_id.items()
            if release_id in appears_release_ids
        ]
        allowed_libraries = self.allowed_libraries(user_id)
        related_rows = []
        for entity_id in related_counts:
            row = self._entity_row(entity_id)
            if row and row[1] in allowed_libraries and row[3] == "artist":
                related_rows.append(row)

        return (
            artist_id,
            artist_row,
            release_by_id,
            album_rows,
            track_rows_by_release,
            track_rows,
            track_count,
            appears_rows,
            related_counts,
            related_rows,
        )

    @_catalog_read
    def music_artist_detail(
        self,
        user_id: str,
        artist_id: str,
        language: str,
        *,
        include_tracks: bool = True,
    ) -> dict:
        (
            artist_id,
            artist_row,
            _release_by_id,
            album_rows,
            track_rows_by_release,
            track_rows,
            track_count,
            appears_rows,
            related_counts,
            related_rows,
        ) = self._music_artist_components(user_id, artist_id, include_tracks)

        all_rows = [
            artist_row,
            *album_rows,
            *appears_rows,
            *track_rows,
            *related_rows,
        ]
        unique_rows = list({row[0]: row for row in all_rows}.values())
        self._seed_hydration_rows(user_id, unique_rows, language)
        self._preload_projected_metadata(
            user_id, [value[0] for value in unique_rows], language
        )

        def track_sort_key(row):
            disc_number, track_number, _duration = self._audio_fields(row[0])
            metadata = (
                self._projected_music_metadata(user_id, row[0], language)
                or self.metadata(user_id, row[0], language)["metadata"]
            )
            return (
                str((metadata or {}).get("title") or "").casefold(),
                disc_number is None,
                disc_number or 0,
                track_number is None,
                track_number or 0,
                str(row[4] or "").casefold(),
                row[0],
            )

        if include_tracks:
            track_rows.sort(key=track_sort_key)
        appears_rows.sort(
            key=lambda row: (
                str(
                    self.metadata(user_id, row[0], language)["metadata"].get("title")
                    or ""
                ).casefold(),
                row[0],
            )
        )
        related_rows.sort(
            key=lambda row: (
                -related_counts.get(row[0], 0),
                str(
                    (self.metadata(user_id, row[0], language)["metadata"] or {}).get(
                        "title"
                    )
                    or row[4]
                    or ""
                ).casefold(),
                row[0],
            )
        )
        dates = self._date_values(
            "",
            {artist_row[1]},
            {value[0] for value in (*album_rows, *appears_rows)},
        )
        artist = self._serialize(
            user_id,
            artist_row,
            self.metadata(user_id, artist_id, language)["metadata"],
            children=[row[0] for row in album_rows],
            language=language,
        )
        # Keep optional art in artist detail, outside the shared offline serializer.
        metadata = artist["metadata"]
        images = metadata.get("images") or {}
        if not images.get("Primary") and (
            sources := self.artist_artwork_references(user_id, artist_id)
        ):
            providers = {
                utaite_artwork.NAME: utaite_artwork.lookup,
                deezer_artwork.NAME: deezer_artwork.lookup,
            }
            query = {"language": language}
            provider = sources[0][0]
            for name, remote_id in sources:
                if version := providers[name].cached_version(self.db, remote_id):
                    query["v"] = version
                    provider = name
                    break
            artist["metadata"] = {
                **metadata,
                "images": {
                    **images,
                    "Primary": {
                        "url": f"/api/catalog/items/{quote(artist_id, safe='')}/images/Primary?{urlencode(query)}",
                        "provider": provider,
                    },
                },
            }
        albums = [
            self._music_album_value(
                user_id,
                row,
                language,
                dates,
                [track[0] for track in track_rows_by_release[row[0]]],
            )
            for row in album_rows
        ]
        albums.sort(
            key=lambda value: (str(value.get("name") or "").casefold(), value["id"])
        )
        appears_in = [
            self._music_album_value(user_id, row, language, dates)
            for row in appears_rows
        ]
        tracks = [
            self._serialize(
                user_id,
                row,
                self.metadata(user_id, row[0], language)["metadata"],
                dates=dates.get(row[0]),
                language=language,
            )
            for row in track_rows
        ]
        related_artists = [
            self._serialize(
                user_id,
                row,
                self.metadata(user_id, row[0], language)["metadata"],
                language=language,
            )
            for row in related_rows
        ]
        return {
            "artist": artist,
            "albums": albums,
            "tracks": tracks,
            "trackCount": track_count,
            "appearsIn": appears_in,
            "relatedArtists": related_artists,
            "catalogGeneration": self._music_catalog_generation(artist_row[1]),
        }

    @_catalog_read
    def music_artist_tracks(self, user_id: str, artist_id: str, language: str) -> dict:
        (
            _artist_id,
            artist_row,
            _release_by_id,
            album_rows,
            _track_rows_by_release,
            track_rows,
            track_count,
            appears_rows,
            _related_counts,
            related_rows,
        ) = self._music_artist_components(user_id, artist_id, True)
        unique_rows = list(
            {
                row[0]: row
                for row in [
                    artist_row,
                    *album_rows,
                    *appears_rows,
                    *track_rows,
                    *related_rows,
                ]
            }.values()
        )
        self._seed_hydration_rows(user_id, unique_rows, language)
        self._preload_projected_metadata(
            user_id, [value[0] for value in unique_rows], language
        )

        def track_sort_key(row):
            disc_number, track_number, _duration = self._audio_fields(row[0])
            metadata = (
                self._projected_music_metadata(user_id, row[0], language)
                or self.metadata(user_id, row[0], language)["metadata"]
            )
            return (
                str((metadata or {}).get("title") or "").casefold(),
                disc_number is None,
                disc_number or 0,
                track_number is None,
                track_number or 0,
                str(row[4] or "").casefold(),
                row[0],
            )

        track_rows.sort(key=track_sort_key)
        tracks = [
            self._serialize(
                user_id,
                row,
                self._projected_music_metadata(user_id, row[0], language)
                or self.metadata(user_id, row[0], language)["metadata"],
                language=language,
                include_track_release_metadata=False,
            )
            for row in track_rows
        ]
        return {
            "tracks": tracks,
            "trackCount": track_count,
            "catalogGeneration": self._music_catalog_generation(artist_row[1]),
        }

    @_catalog_read
    def list_items(
        self,
        user_id: str,
        library_id: str,
        language: str,
        *,
        parent_id: str | None = None,
        page: int = 1,
        page_size: int = 40,
        sort_by: str | None = None,
        sort_order: str = "ascending",
        genres: list[str] | None = None,
        official_ratings: list[str] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        watch_state: str | None = None,
        favorites_only: bool = False,
        artists: list[str] | None = None,
        album_artists: list[str] | None = None,
        album_types: list[str] | None = None,
    ) -> dict:
        genre_keys, rating_keys = _catalog_filter_keys(genres, official_ratings)
        year_from, year_to = _catalog_year_range(year_from, year_to)
        watch_state = _catalog_watch_state(watch_state)
        artist_keys = _catalog_named_filter_keys(artists)
        album_artist_keys = _catalog_named_filter_keys(album_artists)
        album_type_keys = _catalog_named_filter_keys(album_types)
        genre_values = [
            value.strip()
            for value in (genres or [])
            if isinstance(value, str) and value.strip()
        ]
        library = self.require_library(user_id, library_id)
        if parent_id:
            parent = self.require_entity(user_id, parent_id)
            if parent[1] != library_id:
                raise HTTPException(404, "Item not found.")
        if library["type"] == "music" and parent_id is None:
            return self.music_albums(
                user_id,
                language,
                library_id,
                page=page,
                page_size=page_size,
                sort_by=sort_by,
                sort_order=sort_order,
                genres=genre_values,
                official_ratings=official_ratings,
                year_from=year_from,
                year_to=year_to,
                watch_state=watch_state,
                favorites_only=favorites_only,
                artists=artists,
                album_artists=album_artists,
                album_types=album_types,
            )
        if self._read_model_ready():
            if library["type"] == "collection" and parent_id:
                return self._list_collection_members_read_model(
                    user_id,
                    parent_id,
                    language,
                    page=page,
                    page_size=page_size,
                    sort_by=sort_by,
                    sort_order=sort_order,
                    genre_keys=genre_keys,
                    rating_keys=rating_keys,
                    genre_values=genre_values,
                    year_from=year_from,
                    year_to=year_to,
                    watch_state=watch_state,
                    favorites_only=favorites_only,
                    artist_keys=artist_keys,
                    album_artist_keys=album_artist_keys,
                    album_type_keys=album_type_keys,
                )
            return self._list_items_read_model(
                user_id,
                library,
                language,
                parent_id=parent_id,
                page=page,
                page_size=page_size,
                sort_by=sort_by,
                sort_order=sort_order,
                genre_keys=genre_keys,
                rating_keys=rating_keys,
                genre_values=genre_values,
                year_from=year_from,
                year_to=year_to,
                watch_state=watch_state,
                favorites_only=favorites_only,
                artist_keys=artist_keys,
                album_artist_keys=album_artist_keys,
                album_type_keys=album_type_keys,
            )
        if library["type"] == "collection" and parent_id:
            return self._list_collection_members_legacy(
                user_id,
                parent_id,
                language,
                page=page,
                page_size=page_size,
                genre_keys=genre_keys,
                rating_keys=rating_keys,
                year_from=year_from,
                year_to=year_to,
                watch_state=watch_state,
                favorites_only=favorites_only,
                artist_keys=artist_keys,
                album_artist_keys=album_artist_keys,
                album_type_keys=album_type_keys,
            )
        rows = self.db.execute(
            "SELECT id,library_id,parent_id,entity_type,relative_path,season_number,episode_number,episode_end_number,created_at,updated_at FROM library_entities WHERE library_id=? AND parent_id IS ?",
            (library_id, parent_id),
        )
        if (
            genre_keys
            or rating_keys
            or year_from is not None
            or year_to is not None
            or watch_state
            or favorites_only
            or artist_keys
            or album_artist_keys
            or album_type_keys
        ):
            rows = [
                row
                for row in rows
                if _catalog_metadata_matches(
                    self.metadata(user_id, row[0], language)["metadata"],
                    genre_keys,
                    rating_keys,
                    year_from=year_from,
                    year_to=year_to,
                    watch_state=watch_state,
                    favorites_only=favorites_only,
                    user_state=self._state(user_id, row[0]),
                    artist_keys=artist_keys,
                    album_artist_keys=album_artist_keys,
                    album_type_keys=album_type_keys,
                )
            ]
        hierarchy_parent = None
        if parent_id:
            hierarchy_parent = self.require_entity(user_id, parent_id)[3]
        total = len(rows)
        display_rows = rows
        projected_page = False
        if sort_by is None and hierarchy_parent in {"series", "season"}:

            def row_hierarchy_key(row):
                season = row[5]
                episode = row[6]
                if hierarchy_parent == "season":
                    return (
                        episode is None,
                        episode if episode is not None else 0,
                        row[0],
                    )
                return (
                    season is None,
                    season if season is not None else 0,
                    episode is None,
                    episode if episode is not None else 0,
                    row[0],
                )

            ordered_rows = sorted(rows, key=row_hierarchy_key)
            start = (page - 1) * page_size
            display_rows = ordered_rows[start : start + page_size]
        elif sort_by not in {"added", "lastAdded"}:
            projected_rows = self._projected_page_rows(
                library_id,
                parent_id,
                language,
                sort_by,
                sort_order,
                page,
                page_size,
                total,
            )
            if projected_rows is not None:
                display_rows = projected_rows
                projected_page = True
        context = self._context(user_id)
        date_scope = (
            self.allowed_libraries(user_id)
            if library["type"] == "collection"
            else {library_id}
        )
        roots_for_dates = {
            row[0]
            for row in (rows if sort_by in {"added", "lastAdded"} else display_rows)
        }
        date_values = lambda: self._date_values(library_id, date_scope, roots_for_dates)
        dates = context.measure("date_sort", date_values) if context else date_values()
        if sort_by in {"added", "lastAdded"} and display_rows is rows:
            date_field = "addedAt" if sort_by == "added" else "lastAddedAt"
            grouped_rows: dict[str, list] = {}
            for row in rows:
                date_value = (dates.get(row[0]) or {}).get(date_field, "")
                grouped_rows.setdefault(date_value, []).append(row)
            ordered_dates = sorted(
                grouped_rows, reverse=sort_order.lower() == "descending"
            )
            candidate_rows = []
            end = (page - 1) * page_size + page_size
            for date_value in ordered_dates:
                candidate_rows.extend(grouped_rows[date_value])
                if len(candidate_rows) >= end:
                    break
            display_rows = candidate_rows

        def serialize_values():
            context = self._context(user_id)
            if context:
                context.entity_rows.update({row[0]: row for row in display_rows})
            self._preload_state_relationships(user_id, [row[0] for row in display_rows])
            self._preload_projected_states(user_id, [row[0] for row in display_rows])
            self._preload_projected_metadata(
                user_id, [row[0] for row in display_rows], language
            )
            values = []
            for row in display_rows:
                metadata = self.metadata(user_id, row[0], language)["metadata"]
                values.append(
                    self._serialize(
                        user_id,
                        row,
                        metadata,
                        dates=dates.get(row[0]),
                        language=language,
                    )
                )
            return values

        values = (
            context.measure("serialization", serialize_values)
            if context
            else serialize_values()
        )
        if sort_by is None and hierarchy_parent in {"series", "season"}:

            def hierarchy_key(value):
                season = value.get("seasonNumber")
                episode = value.get("episodeNumber")
                if hierarchy_parent == "season":
                    return (
                        episode is None,
                        episode if episode is not None else 0,
                        value["id"],
                    )
                return (
                    season is None,
                    season if season is not None else 0,
                    episode is None,
                    episode if episode is not None else 0,
                    value["id"],
                )

            values.sort(key=hierarchy_key)
        elif display_rows is rows:
            reverse = sort_order.lower() == "descending"
            selected_sort = (
                sort_by
                if sort_by
                in {"rating", "title", "added", "lastAdded", "release", "runtime"}
                else "title"
            )
            key = {
                "added": lambda value: value.get("addedAt") or "",
                "lastAdded": lambda value: value.get("lastAddedAt") or "",
                "release": lambda value: value["metadata"].get("date") or "",
                "rating": lambda value: value["metadata"].get("communityRating") or 0,
                "runtime": lambda value: value["metadata"].get("runtimeMinutes") or 0,
            }.get(selected_sort, lambda value: str(value.get("name") or "").casefold())
            values.sort(
                key=lambda value: (
                    key(value),
                    str(value.get("name") or "").casefold(),
                    value["id"],
                ),
                reverse=reverse,
            )
        if sort_by is None and hierarchy_parent in {"series", "season"}:
            return {
                "items": values,
                "page": page,
                "pageSize": page_size,
                "total": total,
            }
        start = (page - 1) * page_size
        return {
            "items": values if projected_page else values[start : start + page_size],
            "page": page,
            "pageSize": page_size,
            "total": total,
        }

    @staticmethod
    def _search_text(value: str) -> str:
        return normalize_search_text(value)

    @_catalog_read
    def search(
        self,
        user_id: str,
        query: str,
        language: str,
        page: int,
        page_size: int,
        entity_type: str | None = None,
    ) -> dict:
        context = self._read_context.get()

        def measure(stage: str, action):
            return context.measure(stage, action) if context is not None else action()

        if context is not None:
            context.search_query_chars = len(query)
        wanted = measure("search_normalize", lambda: self._search_text(query))
        entity_type = entity_type.strip().lower() if entity_type is not None else None
        if entity_type == "all":
            entity_type = None
        if entity_type is not None and entity_type not in SEARCH_ENTITY_TYPES:
            raise HTTPException(400, "Unsupported search type.")
        if not wanted:
            return _empty_search_page(page, page_size)
        allowed = measure("search_access", lambda: self.allowed_libraries(user_id))
        if not allowed:
            return _empty_search_page(page, page_size)
        configured_language = normalize_metadata_locale(language)
        if configured_language not in MetadataLanguageSettings().get():
            raise HTTPException(400, "Metadata language is not configured.")
        placeholders = ",".join("?" for _ in allowed)
        locale_order = [configured_language]
        if configured_language != "en" and "en" in MetadataLanguageSettings().get():
            locale_order.append("en")
        locale_order.append("original")
        locale_placeholders = ",".join("?" for _ in locale_order)
        read_model_ready = measure("search_read_model_check", self._read_model_ready)
        if read_model_ready:
            if context is not None:
                context.search_mode = "read_model"
            grams_table = (
                "catalog_root_search_grams"
                if self._has_table("catalog_root_search_grams")
                else "catalog_search_grams"
            )
            query_grams = sorted(trigram_set(wanted) if len(wanted) >= 3 else {wanted})
            if context is not None:
                context.search_gram_count = len(query_grams)
            gram_placeholders = ",".join("?" for _ in query_grams)
            locale_rank = (
                "CASE "
                + " ".join(
                    f"WHEN g.locale=? THEN {index}"
                    for index, _ in enumerate(locale_order)
                )
                + " ELSE 99 END"
            )
            if grams_table == "catalog_root_search_grams":
                title_expression = "g.title_sort"
                source_join = ""
                root_filter = "1=1"
            else:
                title_expression = "p.title_sort"
                source_join = "JOIN catalog_item_projection p ON p.entity_id=g.entity_id AND p.locale=g.locale JOIN library_entities e ON e.id=g.entity_id"
                root_filter = "(p.entity_type IN ('artist','release','track') OR (p.parent_id IS NULL AND p.entity_type IN ('movie','series','collection')))"
            match_cte = (
                "WITH scored AS ("
                "SELECT g.entity_id,g.locale," + title_expression + " AS title_sort,"
                "catalog_match_score(?,"
                + title_expression
                + ") AS score,"
                + locale_rank
                + " AS locale_rank "
                f"FROM {grams_table} g {source_join} "
                f"WHERE g.gram IN ({gram_placeholders}) AND g.library_id IN ({placeholders}) "
                f"AND g.locale IN ({locale_placeholders}) AND {root_filter} "
                "GROUP BY g.entity_id,g.locale,title_sort), best AS ("
                "SELECT entity_id,locale,title_sort,score,locale_rank,"
                "ROW_NUMBER() OVER (PARTITION BY entity_id ORDER BY score DESC,locale_rank,title_sort,entity_id) AS locale_choice "
                "FROM scored), matches AS MATERIALIZED ("
                "SELECT entity_id,score,locale_rank,title_sort "
                "FROM best WHERE locale_choice=1 AND score>0), "
                "facet_counts AS MATERIALIZED ("
                "SELECT "
                + ",".join(
                    "COALESCE(SUM(CASE WHEN e.entity_type='"
                    + entity_type_name
                    + "' THEN 1 ELSE 0 END),0) AS "
                    + entity_type_name
                    + "_count"
                    for entity_type_name in SEARCH_ENTITY_TYPES
                )
                + " FROM matches JOIN library_entities e ON e.id=matches.entity_id), "
                "page AS MATERIALIZED ("
            )
            match_params = [
                wanted,
                *locale_order,
                *query_grams,
                *allowed,
                *locale_order,
            ]
            page_filter = "WHERE e.entity_type=? " if entity_type is not None else ""
            page_params = [
                *match_params,
                *([entity_type] if entity_type is not None else []),
                page_size,
                max(0, page - 1) * page_size,
            ]
            # Keep matching, facet counting, ordering, and pagination in SQLite.
            # Returning every fuzzy match to Python caused large libraries to
            # allocate and filter an unbounded list for a page of at most 10.
            page_source = (
                match_cte
                + "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
                "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at,"
                "matches.score,matches.locale_rank,matches.title_sort "
                "FROM matches JOIN library_entities e ON e.id=matches.entity_id "
                + page_filter
                + "ORDER BY matches.score DESC,matches.locale_rank,matches.title_sort,matches.entity_id "
                "LIMIT ? OFFSET ?), "
                "response AS ("
                "SELECT page.id,page.library_id,page.parent_id,page.entity_type,page.relative_path,"
                "page.season_number,page.episode_number,page.episode_end_number,page.created_at,page.updated_at,"
                "facet_counts.movie_count,facet_counts.series_count,facet_counts.collection_count,"
                "facet_counts.release_count,facet_counts.artist_count,facet_counts.track_count "
                "FROM facet_counts LEFT JOIN page ON 1=1) "
                "SELECT * FROM response"
            )
            rows = measure(
                "search_match_and_page_sql",
                lambda: self.db.execute(page_source, page_params),
            )
            first = rows[0]
            facet_counts = {
                entity_type_name: int(first[10 + index] or 0)
                for index, entity_type_name in enumerate(SEARCH_ENTITY_TYPES)
            }
            facets = _search_facets(facet_counts)
            # LEFT JOIN keeps one aggregate row available for empty and
            # out-of-range pages. Such a row has a NULL entity ID.
            page_rows = [row[:10] for row in rows if row[0] is not None]
            total = facets[entity_type] if entity_type else facets["all"]
            if context is not None:
                context.search_match_count = facets["all"]
                context.search_page_rows = len(page_rows)
                context.selected_rows += len(page_rows)
            values = measure(
                "search_hydrate",
                lambda: self._hydrate_rows(user_id, page_rows, language),
            )
            return {
                "items": values,
                "page": page,
                "pageSize": page_size,
                "total": total,
                "facets": facets,
            }
        if not self._has_table("catalog_search"):
            return _empty_search_page(page, page_size)
        if context is not None:
            context.search_mode = "legacy_index"
        indexed = self.db.execute(
            "SELECT s.entity_id,s.locale,s.title,0 "
            "FROM catalog_search s JOIN library_entities e ON e.id=s.entity_id "
            f"WHERE s.library_id IN ({placeholders}) AND s.locale IN ({locale_placeholders}) "
            "AND (e.entity_type IN ('artist','release','track') OR (e.parent_id IS NULL AND e.entity_type IN ('movie','series','collection')))",
            [*allowed, *locale_order],
        )
        indexed_by_entity: dict[str, list[tuple]] = {}
        for indexed_row in indexed:
            indexed_by_entity.setdefault(indexed_row[0], []).append(indexed_row)
        if not indexed_by_entity:
            return _empty_search_page(page, page_size)
        entity_placeholders = ",".join("?" for _ in indexed_by_entity)
        rows = self.db.execute(
            f"SELECT id,library_id,parent_id,entity_type,relative_path,season_number,episode_number,episode_end_number,created_at,updated_at FROM library_entities WHERE id IN ({entity_placeholders}) AND library_id IN ({placeholders}) AND (entity_type IN ('artist','release','track') OR (parent_id IS NULL AND entity_type IN ('movie','series','collection')))",
            [*indexed_by_entity, *allowed],
        )
        ranked = []
        facet_counts: dict[str, int] = {}
        for row in rows:
            candidates = indexed_by_entity[row[0]]
            best = None
            for _, locale, raw_title, _ in candidates:
                title = normalize_search_text(str(raw_title or ""))
                score = match_score(wanted, title)
                if score <= 0:
                    continue
                language_rank = locale_order.index(locale)
                candidate = (-score, language_rank, title)
                best = min(best, candidate) if best is not None else candidate
            if best is None:
                continue
            facet_counts[row[3]] = facet_counts.get(row[3], 0) + 1
            metadata = self.metadata(user_id, row[0], language)["metadata"]
            ranked.append(
                (
                    *best,
                    row[0],
                    row[3],
                    self._serialize(user_id, row, metadata, language=language),
                )
            )
        ranked.sort(key=lambda value: (*value[:3], value[3]))
        values = [
            value[5]
            for value in ranked
            if entity_type is None or value[4] == entity_type
        ]
        start = (page - 1) * page_size
        facets = _search_facets(facet_counts)
        if context is not None:
            context.search_match_count = facets["all"]
            context.search_page_rows = len(values[start : start + page_size])
        return {
            "items": values[start : start + page_size],
            "page": page,
            "pageSize": page_size,
            "total": len(values),
            "facets": facets,
        }

    def update_progress(self, user_id: str, entity_id: str, changes: dict) -> dict:
        self.require_entity(user_id, entity_id)
        if not isinstance(changes, dict):
            raise HTTPException(400, "Invalid playback progress.")
        try:
            position = float(changes.get("positionSeconds"))
            duration_value = changes.get("durationSeconds")
            duration = 0.0 if duration_value is None else float(duration_value)
        except (TypeError, ValueError) as error:
            raise HTTPException(400, "Invalid playback position.") from error
        if not math.isfinite(position) or not math.isfinite(duration):
            raise HTTPException(400, "Invalid playback position.")
        if not self._watch_history_enabled(user_id):
            result = self._direct_state(self._state_row(user_id, entity_id))
            result["following"] = self._following_for_entity(user_id, entity_id)
            if self._entity_row(entity_id)[3] not in {"movie", "series", "artist"}:
                result.pop("following", None)
            return result
        return self.update_state(user_id, entity_id, changes)

    def _queue_track_move_witness(self, entity_id: str) -> None:
        # Account sync owns an outer transaction and schedules its work
        # after that transaction commits, not from inside the nested write.
        if getattr(getattr(self.db, "write_local", None), "cursor", None) is None:
            from app.track_move_witness import enqueue_track_witness

            enqueue_track_witness(self.db, entity_id)

    def record_play_start(self, user_id: str, entity_id: str, changes: dict) -> dict:
        row = self.require_entity(user_id, entity_id)
        if row[3] != "track":
            raise HTTPException(404, "Audio track not found.")
        if not isinstance(changes, dict):
            raise HTTPException(400, "Invalid play-start payload.")
        playback_instance_id = changes.get("playbackInstanceId")
        if not isinstance(playback_instance_id, str):
            raise HTTPException(400, "playbackInstanceId is required.")
        playback_instance_id = playback_instance_id.strip()
        if not playback_instance_id or len(playback_instance_id) > 200:
            raise HTTPException(400, "Invalid playbackInstanceId.")
        if not self._watch_history_enabled(user_id):
            result = self._direct_state(self._state_row(user_id, entity_id))
            result.pop("following", None)
            return result
        if not self._has_table("user_play_events"):
            raise HTTPException(503, "Audio play history is not ready.")

        duration_seconds = self._audio_fields(entity_id)[2]
        now = _now()
        inserted = False
        summary_ready = (
            self._read_model_ready()
            and self._has_table("catalog_user_summary")
            and self._has_table("catalog_entity_summary")
        )
        with self.db.transaction() as cursor:
            cursor.execute(
                "INSERT OR IGNORE INTO user_play_events(user_id,entity_id,playback_instance_id,started_at) VALUES(?,?,?,?)",
                (user_id, entity_id, playback_instance_id, now),
            )
            changed_rows = cursor.execute("SELECT changes()").fetchone()
            inserted = bool(changed_rows and changed_rows[0])
            if inserted:
                from app.discord_webhooks import publish

                publish("music.started", cursor=cursor, user=user_id, entity=entity_id)
                track_state = self._direct_state(
                    self._state_row(user_id, entity_id, cursor)
                )
                was_played = track_state["played"]
                cursor.execute(
                    "INSERT INTO user_item_state(user_id,entity_id,favorite,played,play_count,"
                    "position_seconds,duration_seconds,last_played_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,entity_id) DO UPDATE SET "
                    "favorite=excluded.favorite,played=excluded.played,play_count=excluded.play_count,"
                    "position_seconds=excluded.position_seconds,duration_seconds=excluded.duration_seconds,"
                    "last_played_at=excluded.last_played_at,updated_at=excluded.updated_at",
                    (
                        user_id,
                        entity_id,
                        int(track_state["favorite"]),
                        1,
                        track_state["playCount"] + 1,
                        0,
                        max(duration_seconds, track_state["durationSeconds"]),
                        now,
                        now,
                    ),
                )
                if summary_ready and not was_played:
                    parent_ids = self._state_ancestor_ids(user_id, entity_id, cursor)
                    self._apply_user_leaf_played_delta(
                        cursor, user_id, entity_id, parent_ids, 1, now
                    )
        if inserted:
            self._queue_track_move_witness(entity_id)
            self._invalidate_home_cache(user_id)
        result = self._direct_state(self._state_row(user_id, entity_id))
        result.pop("following", None)
        return result

    def clear_watch_history(self, user_id: str) -> None:
        from app.account_sync import clear_history_barrier

        has_user_summary = self._has_table("catalog_user_summary")
        has_legacy_rollups = self._has_table("catalog_user_rollups")
        has_play_events = self._has_table("user_play_events")
        now = _now()
        with self.db.transaction() as cursor:
            clear_history_barrier(self.db, user_id)
            if has_play_events:
                cursor.execute(
                    "DELETE FROM user_play_events WHERE user_id=?", (user_id,)
                )
            cursor.execute(
                "DELETE FROM user_item_state WHERE user_id=? AND favorite=0",
                (user_id,),
            )
            cursor.execute(
                "UPDATE user_item_state SET played=0,play_count=0,position_seconds=0,duration_seconds=0,last_played_at=NULL,updated_at=? WHERE user_id=? AND favorite=1",
                (now, user_id),
            )
            if has_user_summary:
                cursor.execute(
                    "DELETE FROM catalog_user_summary WHERE user_id=?", (user_id,)
                )
            if has_legacy_rollups:
                cursor.execute(
                    "DELETE FROM catalog_user_rollups WHERE user_id=? AND favorite=0",
                    (user_id,),
                )
                cursor.execute(
                    "UPDATE catalog_user_rollups SET played=0,play_count=0,played_leaf_count=0,unplayed_leaf_count=unplayed_leaf_count+played_leaf_count,position_seconds=0,duration_seconds=0,last_played_at=NULL,updated_at=? WHERE user_id=? AND favorite=1",
                    (now, user_id),
                )
        self._invalidate_home_cache(user_id)

    def _state_ancestor_ids(
        self, user_id: str, entity_id: str, cursor=None
    ) -> list[str]:
        collection_seed = ""
        collection_recursive = ""
        collection_params: list[str] = []
        if self._has_table("collection_members"):
            collection_seed = (
                " UNION SELECT collection.id,collection.parent_id,collection.library_id "
                "FROM collection_members member JOIN library_entities collection "
                "ON collection.id=member.collection_entity_id "
                "JOIN user_library_access grant_access ON grant_access.library_id=collection.library_id "
                "AND grant_access.user_id=? WHERE member.source_entity_id=? "
            )
            collection_recursive = (
                " UNION "
                "SELECT collection.id,collection.parent_id,collection.library_id "
                "FROM ancestors child JOIN collection_members member "
                "ON member.source_entity_id=child.id JOIN library_entities collection "
                "ON collection.id=member.collection_entity_id "
                "JOIN user_library_access grant_access ON grant_access.library_id=collection.library_id "
                "AND grant_access.user_id=?"
            )
            collection_params = [user_id, entity_id, user_id]
        sql = (
            "WITH RECURSIVE ancestors(id,parent_id,library_id) AS ("
            "SELECT parent.id,parent.parent_id,parent.library_id FROM library_entities child "
            "JOIN library_entities parent ON parent.id=child.parent_id "
            "JOIN user_library_access grant_access ON grant_access.library_id=parent.library_id "
            "AND grant_access.user_id=? WHERE child.id=? "
            f"{collection_seed}"
            "UNION "
            "SELECT parent.id,parent.parent_id,parent.library_id FROM ancestors child "
            "JOIN library_entities parent ON parent.id=child.parent_id "
            "JOIN user_library_access grant_access ON grant_access.library_id=parent.library_id "
            "AND grant_access.user_id=?"
            f"{collection_recursive}) SELECT id FROM ancestors"
        )
        params = [
            user_id,
            entity_id,
            *collection_params[:2],
            user_id,
            *collection_params[2:],
        ]
        rows = (
            cursor.execute(sql, params).fetchall()
            if cursor is not None
            else self.db.execute(sql, params)
        )
        return [row[0] for row in rows]

    def _apply_user_leaf_played_delta(
        self,
        cursor,
        user_id: str,
        entity_id: str,
        parent_ids: list[str],
        delta: int,
        now: str,
    ) -> None:
        summary_ids = list(dict.fromkeys([entity_id, *parent_ids]))
        cursor.executemany(
            "INSERT INTO catalog_user_summary(user_id,entity_id,played_leaf_count,updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(user_id,entity_id) DO UPDATE SET "
            "played_leaf_count=MAX(0,catalog_user_summary.played_leaf_count+excluded.played_leaf_count),"
            "updated_at=excluded.updated_at",
            [(user_id, value, delta, now) for value in summary_ids],
        )
        if not parent_ids:
            return
        placeholders = ",".join("?" for _ in parent_ids)
        totals = cursor.execute(
            "SELECT total.entity_id,total.playable_leaf_count,"
            "COALESCE(state.played_leaf_count,0) FROM catalog_entity_summary total "
            "LEFT JOIN catalog_user_summary state ON state.user_id=? AND state.entity_id=total.entity_id "
            f"WHERE total.entity_id IN ({placeholders})",
            [user_id, *parent_ids],
        ).fetchall()
        for parent_id, playable_count, played_count in totals:
            parent = self._direct_state(self._state_row(user_id, parent_id, cursor))
            parent_played = int(playable_count or 0) > 0 and int(
                played_count or 0
            ) >= int(playable_count or 0)
            cursor.execute(
                "INSERT INTO user_item_state(user_id,entity_id,favorite,played,play_count,"
                "position_seconds,duration_seconds,last_played_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,entity_id) DO UPDATE SET "
                "favorite=excluded.favorite,played=excluded.played,play_count=excluded.play_count,"
                "position_seconds=excluded.position_seconds,duration_seconds=excluded.duration_seconds,"
                "last_played_at=excluded.last_played_at,updated_at=excluded.updated_at",
                (
                    user_id,
                    parent_id,
                    int(parent["favorite"]),
                    int(parent_played),
                    parent["playCount"] + int(parent_played and not parent["played"]),
                    0,
                    parent["durationSeconds"],
                    now if parent_played else parent.get("lastPlayedAt"),
                    now,
                ),
            )

    def _update_without_explicit_played(
        self,
        user_id: str,
        entity_id: str,
        changes: dict,
        forced_played: bool | None = None,
    ) -> dict:
        entity = self.require_entity(user_id, entity_id)
        current = self._direct_state(self._state_row(user_id, entity_id))
        has_progress = "positionSeconds" in changes or "durationSeconds" in changes
        try:
            position = float(changes.get("positionSeconds", current["positionSeconds"]))
            duration = float(changes.get("durationSeconds", current["durationSeconds"]))
        except (TypeError, ValueError) as error:
            raise HTTPException(400, "Invalid playback position.") from error
        if not math.isfinite(position) or not math.isfinite(duration):
            raise HTTPException(400, "Invalid playback position.")
        position = max(0.0, position)
        duration = max(0.0, duration)
        favorite = bool(changes.get("favorite", current["favorite"]))
        played = (
            bool(forced_played)
            if forced_played is not None
            else (
                bool(duration and position / duration >= 0.9)
                if has_progress
                else current["played"]
            )
        )
        persisted_position = 0.0 if forced_played is False or played else position
        now = _now()
        timestamp = (
            now
            if forced_played is True
            or (has_progress and (persisted_position or played))
            else current.get("lastPlayedAt")
        )
        summary_ready = (
            self._read_model_ready()
            and self._has_table("catalog_user_summary")
            and self._has_table("catalog_entity_summary")
        )
        changed_played = played != current["played"]
        parent_ids: list[str] = []
        with self.db.transaction() as cursor:
            parent_ids = (
                self._state_ancestor_ids(user_id, entity_id, cursor)
                if changed_played and entity[3] in {"movie", "episode", "track"}
                else []
            )
            previous_play_count = current["playCount"]
            next_play_count = previous_play_count + int(
                played and not current["played"]
            )
            cursor.execute(
                "INSERT INTO user_item_state(user_id,entity_id,favorite,played,play_count,"
                "position_seconds,duration_seconds,last_played_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,entity_id) DO UPDATE SET "
                "favorite=excluded.favorite,played=excluded.played,play_count=excluded.play_count,"
                "position_seconds=excluded.position_seconds,duration_seconds=excluded.duration_seconds,"
                "last_played_at=excluded.last_played_at,updated_at=excluded.updated_at",
                (
                    user_id,
                    entity_id,
                    int(favorite),
                    int(played),
                    next_play_count,
                    persisted_position,
                    duration,
                    timestamp,
                    now,
                ),
            )
            if (
                changed_played
                and entity[3] in {"movie", "episode", "track"}
                and summary_ready
            ):
                self._apply_user_leaf_played_delta(
                    cursor,
                    user_id,
                    entity_id,
                    parent_ids,
                    1 if played else -1,
                    now,
                )
        if entity[3] == "track" and (favorite or persisted_position or played):
            self._queue_track_move_witness(entity_id)
        self._invalidate_home_cache(user_id)
        result = self._direct_state(self._state_row(user_id, entity_id))
        if summary_ready:
            summary = self.db.execute(
                "SELECT total.playable_leaf_count,COALESCE(state.played_leaf_count,0) "
                "FROM catalog_entity_summary total LEFT JOIN catalog_user_summary state "
                "ON state.user_id=? AND state.entity_id=total.entity_id WHERE total.entity_id=?",
                (user_id, entity_id),
            )
            if summary:
                total, completed = map(int, summary[0])
                if total > 0:
                    result["played"] = completed >= total
                    result["unplayedItemCount"] = max(0, total - completed)
        result["following"] = self._following_for_entity(user_id, entity_id)
        if entity[3] not in {"movie", "series", "artist"}:
            result.pop("following", None)
        return result

    def update_state(self, user_id: str, entity_id: str, changes: dict) -> dict:
        entity = self.require_entity(user_id, entity_id)
        if not isinstance(changes, dict):
            raise HTTPException(400, "Invalid item state.")
        following_change = changes.get("following")
        if following_change is not None and not isinstance(following_change, bool):
            raise HTTPException(400, "Invalid follow state.")
        if following_change is not None:
            from app.notifications import FollowService

            FollowService(self.db).set_for_entity(user_id, entity_id, following_change)
            if set(changes) <= {"following"}:
                self._invalidate_home_cache(user_id)
                result = self._state(user_id, entity_id)
                if self._entity_row(entity_id)[3] not in {
                    "movie",
                    "series",
                    "artist",
                }:
                    result.pop("following", None)
                return result
        if "played" not in changes:
            return self._update_without_explicit_played(user_id, entity_id, changes)
        if entity[3] in {"movie", "episode", "track"} and (
            self._read_model_ready()
            and self._has_table("catalog_user_summary")
            and self._has_table("catalog_entity_summary")
        ):
            return self._update_without_explicit_played(
                user_id, entity_id, changes, forced_played=bool(changes["played"])
            )
        entities, children, parents = self._relationship_graph_for_entity(
            user_id, entity_id
        )
        current_row = self._state_row(user_id, entity_id)
        current = self._direct_state(current_row)
        try:
            position = float(changes.get("positionSeconds", current["positionSeconds"]))
            duration = float(changes.get("durationSeconds", current["durationSeconds"]))
        except (TypeError, ValueError) as error:
            raise HTTPException(400, "Invalid playback position.") from error
        if not math.isfinite(position) or not math.isfinite(duration):
            raise HTTPException(400, "Invalid playback position.")
        position = max(0.0, position)
        duration = max(0.0, duration)
        explicit_played = changes.get("played")
        played = (
            bool(explicit_played)
            if explicit_played is not None
            else bool(duration and position / duration >= 0.9)
        )
        favorite = bool(changes.get("favorite", current["favorite"]))
        descendants = (
            self._walk_children(entity_id, children)
            if explicit_played is not None
            else []
        )
        affected = [entity_id, *descendants]
        ancestor_ids = self._walk_parents(entity_id, parents)
        now = _now()
        with self.db.transaction() as cursor:
            states = {
                affected_id: self._direct_state(
                    self._state_row(user_id, affected_id, cursor)
                )
                for affected_id in affected
            }
            original_played = {
                affected_id: state["played"] for affected_id, state in states.items()
            }
            states[entity_id].update(
                favorite=favorite,
                played=played,
                positionSeconds=0 if played or explicit_played is False else position,
                durationSeconds=duration,
            )
            if explicit_played is False:
                for descendant_id in descendants:
                    states[descendant_id].update(played=False, positionSeconds=0)
            elif explicit_played is True:
                for descendant_id in descendants:
                    states[descendant_id].update(played=True, positionSeconds=0)
            for ancestor_id in ancestor_ids:
                leaves = self._playable_descendants(ancestor_id, entities, children)
                if not leaves:
                    continue
                leaf_states = [
                    states.get(leaf_id)
                    or self._direct_state(self._state_row(user_id, leaf_id, cursor))
                    for leaf_id in leaves
                ]
                ancestor = self._direct_state(
                    self._state_row(user_id, ancestor_id, cursor)
                )
                ancestor.update(
                    played=all(state["played"] for state in leaf_states),
                    positionSeconds=0,
                )
                states[ancestor_id] = ancestor
                affected.append(ancestor_id)
            for affected_id in dict.fromkeys(affected):
                state = states[affected_id]
                was_played = original_played.get(affected_id, False)
                next_played = bool(state["played"])
                play_count = state["playCount"] + int(next_played and not was_played)
                cursor.execute(
                    "INSERT INTO user_item_state(user_id,entity_id,favorite,played,play_count,position_seconds,duration_seconds,last_played_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(user_id,entity_id) DO UPDATE SET favorite=excluded.favorite,played=excluded.played,play_count=excluded.play_count,position_seconds=excluded.position_seconds,duration_seconds=excluded.duration_seconds,last_played_at=excluded.last_played_at,updated_at=excluded.updated_at",
                    (
                        user_id,
                        affected_id,
                        int(state["favorite"]),
                        int(next_played),
                        play_count,
                        state["positionSeconds"],
                        state["durationSeconds"],
                        (
                            now
                            if state["positionSeconds"] or next_played
                            else state.get("lastPlayedAt")
                        ),
                        now,
                    ),
                )
        if self._has_table("catalog_user_summary"):
            from app.catalog_read_model import CatalogReadModel

            CatalogReadModel(self.db).refresh_user_entities(user_id, affected)
        self._invalidate_home_cache(user_id)
        result = self._state(user_id, entity_id)
        if self._entity_row(entity_id)[3] not in {"movie", "series", "artist"}:
            result.pop("following", None)
        return result

    @_catalog_read
    def favorites(
        self,
        user_id: str,
        language: str,
        page: int,
        page_size: int,
        sort_by: str,
        sort_order: str,
    ) -> dict:
        allowed = self.allowed_libraries(user_id)
        if not allowed:
            return {"items": [], "page": page, "pageSize": page_size, "total": 0}
        placeholders = ",".join("?" for _ in allowed)
        if self._read_model_ready():
            total_rows = self.db.execute(
                f"SELECT COUNT(*) FROM user_item_state s JOIN library_entities e ON e.id=s.entity_id WHERE s.user_id=? AND s.favorite=1 AND e.library_id IN ({placeholders})",
                [user_id, *allowed],
            )
            total = int(total_rows[0][0] or 0) if total_rows else 0
            direction = "DESC" if sort_order.lower() == "descending" else "ASC"
            order = (
                "p.title_sort"
                if sort_by.lower() not in {"datecreated", "dateadded"}
                else "x.added_sort_ns"
            )
            rows = self.db.execute(
                f"SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at,x.added_sort_ns,x.last_added_sort_ns "
                f"FROM user_item_state s JOIN library_entities e ON e.id=s.entity_id JOIN catalog_entity_summary x ON x.entity_id=e.id "
                f"JOIN catalog_item_projection p ON p.entity_id=e.id AND p.locale=? "
                f"WHERE s.user_id=? AND s.favorite=1 AND e.library_id IN ({placeholders}) "
                f"ORDER BY {order} {direction},e.id {direction} LIMIT ? OFFSET ?",
                [language, user_id, *allowed, page_size, max(0, page - 1) * page_size],
            )
            dates = {
                row[0]: {
                    "addedAt": _date_from_ns(row[10]) or row[8],
                    "lastAddedAt": _date_from_ns(row[11]) or row[8],
                }
                for row in rows
            }
            values = self._hydrate_rows(
                user_id, [row[:10] for row in rows], language, dates
            )
            return {
                "items": values,
                "page": page,
                "pageSize": page_size,
                "total": total,
            }
        rows = self.db.execute(
            f"SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at FROM user_item_state s JOIN library_entities e ON e.id=s.entity_id WHERE s.user_id=? AND s.favorite=1 AND e.library_id IN ({placeholders})",
            [user_id, *allowed],
        )
        values = self._hydrate_rows(user_id, [row[:10] for row in rows], language)
        key = (
            (lambda value: value.get("dateAdded") or "")
            if sort_by.lower() in {"datecreated", "dateadded"}
            else (lambda value: str(value.get("name") or "").casefold())
        )
        values.sort(
            key=lambda value: (key(value), value["id"]),
            reverse=sort_order.lower() == "descending",
        )
        start = (page - 1) * page_size
        return {
            "items": values[start : start + page_size],
            "page": page,
            "pageSize": page_size,
            "total": len(values),
        }

    @staticmethod
    def _similar_terms(metadata: dict) -> set[str]:
        """Return normalized genre or tag terms from one metadata payload."""
        return {
            str(value).casefold()
            for value in (metadata.get("genres") or metadata.get("tags") or [])
        }

    def _similar_from_genre_index(
        self,
        user_id: str,
        entity_id: str,
        language: str,
        limit: int,
        source_row: tuple,
        allowed: set[str],
    ) -> list[dict] | None:
        """Rank candidates from the persisted genre read model."""
        genre_rows = self.db.execute(
            "SELECT genre_key FROM catalog_item_genres WHERE entity_id=? AND locale=?",
            (entity_id, normalize_metadata_locale(language)),
        )
        keys = [row[0] for row in genre_rows]
        if not keys:
            return None

        allowed_placeholders = ",".join("?" for _ in allowed)
        genre_placeholders = ",".join("?" for _ in keys)
        rows = self.db.execute(
            "WITH ranked AS ("
            "SELECT g.entity_id,COUNT(*) AS score,MIN(p.title_sort) AS title_sort "
            "FROM catalog_item_genres g "
            "JOIN catalog_item_projection p "
            "ON p.entity_id=g.entity_id AND p.locale=g.locale "
            f"WHERE g.locale=? AND g.genre_key IN ({genre_placeholders}) "
            f"AND g.entity_id<>? AND g.library_id IN ({allowed_placeholders}) "
            "AND g.entity_type=? "
            "GROUP BY g.entity_id "
            "ORDER BY score DESC,title_sort,g.entity_id LIMIT ?) "
            "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
            "e.season_number,e.episode_number,e.episode_end_number,e.created_at,"
            "e.updated_at "
            "FROM ranked JOIN library_entities e "
            "ON e.id=ranked.entity_id "
            "ORDER BY ranked.score DESC,ranked.title_sort,ranked.entity_id",
            [
                normalize_metadata_locale(language),
                *keys,
                entity_id,
                *allowed,
                source_row[3],
                limit,
            ],
        )
        return self._hydrate_rows(user_id, [row[:10] for row in rows], language)

    def _similar_from_metadata(
        self,
        user_id: str,
        entity_id: str,
        language: str,
        limit: int,
        source_row: tuple,
        source_terms: set[str],
        allowed: set[str],
    ) -> list[dict]:
        """Rank and serialize a bounded sample using metadata terms."""
        # Oversample a small result page without hydrating every same-type entity.
        candidate_limit = min(256, max(64, limit * 16))
        rows = self.db.execute(
            "SELECT id,library_id,parent_id,entity_type,relative_path,season_number,"
            "episode_number,episode_end_number,created_at,updated_at "
            "FROM library_entities WHERE id<>? "
            "AND library_id IN (SELECT value FROM json_each(?)) "
            "AND entity_type=? LIMIT ?",
            [entity_id, json.dumps(sorted(allowed)), source_row[3], candidate_limit],
        )
        ranked = []
        for row in rows:
            metadata = self.metadata(user_id, row[0], language)["metadata"]
            score = len(source_terms & self._similar_terms(metadata))
            if score:
                ranked.append(
                    (
                        -score,
                        str(metadata.get("title") or "").casefold(),
                        row[0],
                        row,
                        metadata,
                    )
                )
        ranked.sort(key=lambda value: value[:3])
        return [
            self._serialize(user_id, row, metadata, language=language)
            for _, _, _, row, metadata in ranked[:limit]
        ]

    @_catalog_read
    def similar(
        self, user_id: str, entity_id: str, language: str, limit: int = 8
    ) -> dict:
        source_row = self.require_entity(user_id, entity_id)
        source = self.metadata(user_id, entity_id, language)["metadata"]
        source_terms = self._similar_terms(source)
        if not source_terms:
            return {"items": []}

        allowed = self.allowed_libraries(user_id)
        if (
            allowed
            and self._read_model_ready()
            and self._has_table("catalog_item_genres")
        ):
            indexed = self._similar_from_genre_index(
                user_id, entity_id, language, limit, source_row, allowed
            )
            if indexed is not None:
                return {"items": indexed}

        # The metadata fallback is used while the indexed genre model is not ready.
        return {
            "items": self._similar_from_metadata(
                user_id, entity_id, language, limit, source_row, source_terms, allowed
            )
        }

    @_catalog_read
    def detail(
        self,
        user_id: str,
        entity_id: str,
        language: str,
        season_id: str | None = None,
        section: str | None = None,
        page: int = 1,
        page_size: int = 40,
    ) -> dict:
        """Return the bounded data needed to render one detail route."""
        if section not in {None, "header", "episodes", "similar", "credits"}:
            raise HTTPException(400, "Unsupported detail section.")
        row = self.require_entity(user_id, entity_id)
        root_row = row
        if row[3] == "episode" and row[2]:
            season_row = self.require_entity(user_id, row[2])
            root_row = (
                self.require_entity(user_id, season_row[2])
                if season_row[2]
                else season_row
            )
            season_id = season_id or season_row[0]
        elif row[3] == "season" and row[2]:
            root_row = self.require_entity(user_id, row[2])
            season_id = season_id or row[0]

        if section == "credits":
            metadata = self.metadata(
                user_id, entity_id, language, include_credits=True
            )["metadata"]
            return {"credits": metadata.get("credits", {"cast": [], "crew": []})}
        if section == "similar":
            return {
                "similar": (
                    []
                    if row[3] == "episode"
                    else self.similar(user_id, entity_id, language)["items"]
                )
            }

        season_rows: list[tuple] = []
        episode_rows: list[tuple] = []
        collection_rows: list[tuple] = []
        episode_total = 0
        if root_row[3] == "series":
            season_rows = self.db.execute(
                "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
                "FROM catalog_item_projection p JOIN library_entities e ON e.id=p.entity_id "
                "WHERE p.locale=? AND p.library_id=? AND p.parent_id=? "
                "ORDER BY e.season_number IS NULL,e.season_number,e.relative_path COLLATE NOCASE,e.id",
                (language, root_row[1], root_row[0]),
            )
            season_ids = {value[0] for value in season_rows}
            if season_id not in season_ids:
                preferred = next(
                    (value for value in season_rows if value[5] == 1),
                    season_rows[0] if season_rows else None,
                )
                season_id = preferred[0] if preferred else None
            if season_id:
                episode_query = (
                    "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
                    "FROM catalog_item_projection p JOIN library_entities e ON e.id=p.entity_id "
                    "WHERE p.locale=? AND p.library_id=? AND p.parent_id=? "
                    "ORDER BY e.episode_number IS NULL,e.episode_number,e.relative_path COLLATE NOCASE,e.id"
                )
                episode_params: list[object] = [language, root_row[1], season_id]
                if section == "episodes":
                    count_rows = self.db.execute(
                        "SELECT COUNT(*) FROM catalog_item_projection p "
                        "WHERE p.locale=? AND p.library_id=? AND p.parent_id=?",
                        episode_params,
                    )
                    episode_total = int(count_rows[0][0] or 0) if count_rows else 0
                    episode_query += " LIMIT ? OFFSET ?"
                    episode_params.extend([page_size, max(0, page - 1) * page_size])
                if section in {None, "episodes"}:
                    episode_rows = self.db.execute(episode_query, episode_params)
                    if section is None:
                        episode_total = len(episode_rows)
        elif row[3] == "collection" and section is None:
            allowed = sorted(self.allowed_libraries(user_id))
            placeholders = ",".join("?" for _ in allowed)
            member_table = (
                "catalog_collection_member_projection"
                if self._has_table("catalog_collection_member_projection")
                else "collection_members"
            )
            collection_rows = list(
                self.db.execute(
                    "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
                    f"FROM {member_table} m "
                    "JOIN catalog_item_projection p ON p.entity_id=m.source_entity_id AND p.locale=? "
                    "JOIN library_entities e ON e.id=p.entity_id "
                    f"WHERE m.collection_entity_id=? AND p.library_id IN ({placeholders}) "
                    "ORDER BY m.position,e.id",
                    [language, row[0], *allowed],
                )
                if allowed and self._has_table("collection_members")
                else []
            )

        if section == "episodes":
            selected_hydration_rows = episode_rows
        elif section == "header":
            selected_hydration_rows = [row, root_row, *season_rows]
        else:
            selected_hydration_rows = [
                row,
                root_row,
                *season_rows,
                *episode_rows,
                *collection_rows,
            ]
        hydration_rows = list(
            {value[0]: value for value in selected_hydration_rows}.values()
        )
        self._seed_hydration_rows(user_id, hydration_rows, language)
        hydrated = {
            value[0]: self._serialize(
                user_id,
                value,
                self.metadata(user_id, value[0], language)["metadata"],
                language=language,
            )
            for value in hydration_rows
        }
        generation_rows = (
            self.db.execute(
                "SELECT generation FROM catalog_library_summary WHERE library_id=?",
                (row[1],),
            )
            if self._has_table("catalog_library_summary")
            else []
        )
        generation = int(generation_rows[0][0]) if generation_rows else 0
        if section == "episodes":
            return {
                "episodes": [hydrated[value[0]] for value in episode_rows],
                "selectedSeasonId": season_id,
                "page": page,
                "pageSize": page_size,
                "total": episode_total,
                "rootEntityId": root_row[0],
                "catalogGeneration": generation,
            }
        item_metadata = self.metadata(
            user_id, entity_id, language, include_credits=section is None
        )["metadata"]
        item_children = (
            [value[0] for value in season_rows]
            if row[0] == root_row[0] and root_row[3] == "series"
            else (
                [value[0] for value in collection_rows]
                if row[3] == "collection"
                else []
            )
        )
        item = self._serialize(
            user_id, row, item_metadata, item_children, language=language
        )
        if section == "header":
            return {
                "item": item,
                "backgroundItem": (
                    hydrated[root_row[0]] if root_row[0] != row[0] else None
                ),
                "seasons": [hydrated[value[0]] for value in season_rows],
                "selectedSeasonId": season_id,
                "rootEntityId": root_row[0],
                "catalogGeneration": generation,
            }
        return {
            "item": item,
            "backgroundItem": (
                hydrated[root_row[0]] if root_row[0] != row[0] else None
            ),
            "seasons": [hydrated[value[0]] for value in season_rows],
            "selectedSeasonId": season_id,
            "episodes": [hydrated[value[0]] for value in episode_rows],
            "similar": (
                []
                if row[3] == "episode"
                else self.similar(user_id, entity_id, language)["items"]
            ),
            "collectionItems": (
                [hydrated[value[0]] for value in collection_rows]
                if row[3] == "collection"
                else None
            ),
            "rootEntityId": root_row[0],
            "catalogGeneration": generation,
        }

    def _home_series_name(
        self,
        user_id: str,
        language: str,
        series_id: str | None,
        names: dict[str, str],
    ) -> str | None:
        if not series_id:
            return None
        if series_id not in names:
            series_row = self._entity_row(series_id)
            series_metadata = self._series_metadata(user_id, series_id, language) or {}
            names[series_id] = str(
                series_metadata.get("title")
                or Path(series_row[4] if series_row else "").stem
                or "Series"
            )
        return names[series_id]

    def _home_discovery_items(
        self,
        user_id: str,
        language: str,
        allowed: set[str],
        *,
        result_limit: int = HOME_DISCOVERY_CANDIDATE_LIMIT,
    ) -> list[dict]:
        context = self._context(user_id)
        read_model_ready = self._read_model_ready() and self._has_table(
            "catalog_entity_summary"
        )
        candidates: list[tuple[int | str, str, tuple, dict[str, str]]] = []
        for library_id in sorted(allowed):
            for entity_type in ("movie", "series"):
                if read_model_ready:
                    sort_column = (
                        "added_sort_ns"
                        if entity_type == "series"
                        else "last_added_sort_ns"
                    )

                    def select_projected_rows():
                        return self.db.execute(
                            "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
                            "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at,"
                            "s.added_sort_ns,s.last_added_sort_ns "
                            "FROM catalog_entity_summary s JOIN library_entities e "
                            "ON e.id=s.entity_id "
                            "WHERE s.library_id=? AND s.entity_type=? AND s.parent_id IS NULL "
                            f"ORDER BY s.{sort_column} DESC,s.entity_id LIMIT ?",
                            (library_id, entity_type, HOME_DISCOVERY_CANDIDATE_LIMIT),
                        )

                    rows = (
                        context.measure("home_discovery_sql", select_projected_rows)
                        if context
                        else select_projected_rows()
                    )
                    for row in rows:
                        rank = row[10] if entity_type == "series" else row[11]
                        candidates.append(
                            (
                                int(rank or 0),
                                row[0],
                                row[:10],
                                {
                                    "addedAt": _date_from_ns(row[10]) or row[8] or "",
                                    "lastAddedAt": _date_from_ns(row[11])
                                    or row[8]
                                    or "",
                                },
                            )
                        )
                else:

                    def select_fallback_rows():
                        return self.db.execute(
                            "SELECT id,library_id,parent_id,entity_type,relative_path,"
                            "season_number,episode_number,episode_end_number,created_at,updated_at "
                            "FROM library_entities WHERE library_id=? AND entity_type=? "
                            "AND parent_id IS NULL ORDER BY created_at DESC,id LIMIT ?",
                            (library_id, entity_type, HOME_DISCOVERY_CANDIDATE_LIMIT),
                        )

                    rows = (
                        context.measure("home_discovery_sql", select_fallback_rows)
                        if context
                        else select_fallback_rows()
                    )
                    for row in rows:
                        created_at = str(row[8] or "")
                        candidates.append(
                            (
                                created_at,
                                row[0],
                                row,
                                {"addedAt": created_at, "lastAddedAt": created_at},
                            )
                        )

        candidates.sort(key=lambda value: value[1])
        candidates.sort(key=lambda value: value[0], reverse=True)
        # Only hydrate the ranked prefix this caller can return. The aggregate
        # Home and derived rows still use the full discovery pool.
        selected = candidates[:result_limit]
        rows = [value[2] for value in selected]
        dates = {value[1]: value[3] for value in selected}
        self._preload_projected_states(user_id, [row[0] for row in rows])
        self._preload_projected_metadata(user_id, [row[0] for row in rows], language)
        return self._hydrate_rows(user_id, rows, language, dates)

    @_catalog_read
    def home_featured(
        self, user_id: str, language: str, *, limit: int | None = None
    ) -> list[dict]:
        allowed = self.allowed_libraries(user_id)
        if not allowed:
            return []
        return self._home_discovery_items(
            user_id,
            language,
            allowed,
            result_limit=min(limit, 25) if limit is not None else 25,
        )

    @_catalog_read
    def home_recommendations(self, user_id: str, language: str) -> list[dict]:
        """Return a grant-filtered recommendation row using bounded local history."""
        if not self._watch_history_enabled(user_id) or not self._read_model_ready():
            return []
        if not all(
            self._has_table(table)
            for table in (
                "catalog_item_genres",
                "catalog_item_projection",
                "catalog_entity_summary",
            )
        ):
            return []

        # The sample is indexed by user and activity time. A bounded sample keeps
        # both profile construction and per-request work independent of history size.
        activity = self.db.execute(
            "WITH state_sample AS ("
            " SELECT entity_id,last_played_at,updated_at FROM user_item_state"
            " WHERE user_id=? AND last_played_at IS NOT NULL"
            " ORDER BY COALESCE(last_played_at,updated_at) DESC,entity_id LIMIT ?"
            "), recent AS ("
            " SELECT e.id AS entity_id,"
            " CASE WHEN e.entity_type='episode' THEN series.id ELSE e.id END AS profile_id,"
            " ROW_NUMBER() OVER (ORDER BY COALESCE(sample.last_played_at,sample.updated_at) DESC,e.id) AS activity_rank"
            " FROM state_sample sample"
            " JOIN library_entities e ON e.id=sample.entity_id"
            " JOIN user_library_access access ON access.user_id=? AND access.library_id=e.library_id"
            " LEFT JOIN library_entities season ON e.entity_type='episode' AND season.id=e.parent_id"
            " LEFT JOIN library_entities series ON series.id=season.parent_id"
            " WHERE e.entity_type IN ('movie','episode')"
            " ORDER BY COALESCE(sample.last_played_at,sample.updated_at) DESC,e.id LIMIT ?"
            ") "
            "SELECT genre.genre_key,SUM(?-recent.activity_rank) AS affinity"
            " FROM recent JOIN catalog_item_genres genre"
            " ON genre.entity_id=recent.profile_id AND genre.locale=?"
            " GROUP BY genre.genre_key"
            " ORDER BY affinity DESC,genre.genre_key ASC LIMIT ?",
            (
                user_id,
                HOME_RECOMMENDATION_ACTIVITY_SAMPLE_LIMIT,
                user_id,
                HOME_RECOMMENDATION_HISTORY_LIMIT,
                HOME_RECOMMENDATION_HISTORY_LIMIT + 1,
                language,
                HOME_RECOMMENDATION_GENRE_LIMIT,
            ),
        )
        if not activity:
            return []

        affinities = {row[0]: int(row[1] or 0) for row in activity}
        candidates: dict[str, tuple[tuple, int, float, str]] = {}
        for genre_key, affinity in affinities.items():
            for entity_type in ("movie", "series"):
                rows = self.db.execute(
                    "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
                    "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at,"
                    "p.rating_sort,p.title_sort "
                    "FROM user_library_access access "
                    "CROSS JOIN catalog_item_genres genre "
                    "JOIN catalog_item_projection p ON p.entity_id=genre.entity_id AND p.locale=genre.locale "
                    "JOIN library_entities e ON e.id=genre.entity_id "
                    "WHERE access.user_id=? AND genre.library_id=access.library_id "
                    "AND genre.locale=? AND genre.genre_key=? AND genre.entity_type=? "
                    "AND e.parent_id IS NULL LIMIT ?",
                    (
                        user_id,
                        language,
                        genre_key,
                        entity_type,
                        HOME_RECOMMENDATION_CANDIDATES_PER_GENRE,
                    ),
                )
                for row in rows:
                    previous = candidates.get(row[0])
                    affinity_score = affinity + (previous[1] if previous else 0)
                    candidates[row[0]] = (
                        row[:10],
                        affinity_score,
                        float(row[10] or 0),
                        str(row[11] or row[4] or ""),
                    )
        if not candidates:
            return []

        # Hydrate state only for the bounded candidate batch; watched and
        # currently-resumable entries already have dedicated Home rows.
        candidate_ids = list(candidates)
        excluded: set[str] = set()
        for start in range(0, len(candidate_ids), 400):
            batch = candidate_ids[start : start + 400]
            placeholders = ",".join("?" for _ in batch)
            excluded.update(
                row[0]
                for row in self.db.execute(
                    f"SELECT entity_id FROM user_item_state WHERE user_id=? "
                    f"AND entity_id IN ({placeholders}) "
                    "AND (played=1 OR position_seconds>0)",
                    [user_id, *batch],
                )
            )
        ranked_ids = sorted(
            (entity_id for entity_id in candidates if entity_id not in excluded),
            key=lambda entity_id: (
                -candidates[entity_id][1],
                -candidates[entity_id][2],
                candidates[entity_id][3].casefold(),
                entity_id,
            ),
        )[:HOME_RECOMMENDATION_RESULT_LIMIT]
        rows = [candidates[entity_id][0] for entity_id in ranked_ids]
        if not rows:
            return []
        self._preload_projected_states(user_id, ranked_ids)
        return self._hydrate_rows(user_id, rows, language)

    @_catalog_read
    def home_continue_watching(self, user_id: str, language: str) -> list[dict]:
        select_rows = lambda: self.db.execute(
            "WITH recent AS ("
            " SELECT entity_id,last_played_at,updated_at,position_seconds,duration_seconds "
            " FROM user_item_state WHERE user_id=? AND played=0 "
            " AND duration_seconds>0 AND position_seconds>0 "
            " ORDER BY COALESCE(last_played_at,updated_at) DESC,entity_id LIMIT ?"
            ") SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at,series.id,s.last_played_at,s.updated_at "
            "FROM recent s JOIN library_entities e ON e.id=s.entity_id "
            "JOIN user_library_access access ON access.user_id=? AND access.library_id=e.library_id "
            "LEFT JOIN library_entities season ON e.entity_type='episode' AND season.id=e.parent_id "
            "LEFT JOIN library_entities series ON series.id=season.parent_id "
            "WHERE e.entity_type IN ('movie','episode')",
            [user_id, HOME_CONTINUE_STATE_SAMPLE_LIMIT, user_id],
        )
        context = self._context(user_id)
        rows = (
            context.measure("home_continue_watching_sql", select_rows)
            if context
            else select_rows()
        )
        rows.sort(key=lambda row: row[0])
        rows.sort(key=lambda row: row[11] or row[12] or "", reverse=True)
        rows = rows[:18]
        ids = [row[0] for row in rows] + [row[10] for row in rows if row[10]]
        self._preload_projected_states(user_id, ids)
        self._preload_projected_metadata(user_id, ids, language)
        series_names: dict[str, str] = {}
        return [
            self._serialize(
                user_id,
                row[:10],
                self.metadata(user_id, row[0], language)["metadata"],
                series_name=self._home_series_name(
                    user_id, language, row[10], series_names
                ),
                language=language,
            )
            for row in rows
        ]

    @_catalog_read
    def home_next_up(self, user_id: str, language: str) -> list[dict]:
        def select_rows():
            if not self.db.execute(
                "SELECT 1 FROM user_item_state WHERE user_id=? AND played=1 LIMIT 1",
                [user_id],
            ):
                return []
            published_exists = self._read_model_ready()
            published_join = (
                " LEFT JOIN catalog_entity_summary published ON "
                "published.entity_id=candidate.id "
                if published_exists
                else ""
            )
            published_filter = (
                " AND published.entity_id IS NOT NULL " if published_exists else ""
            )
            # Prevent CTE flattening from duplicating the correlated candidate lookup.
            return self.db.execute(
                "WITH completed_episode_sample AS ("
                " SELECT e.id AS anchor_id,e.library_id,"
                "e.parent_id AS anchor_season_id,"
                " e.season_number AS anchor_season_number,"
                "e.episode_number AS anchor_episode_number,"
                " e.episode_end_number AS anchor_episode_end_number,"
                "e.relative_path AS anchor_path,"
                " series.id AS series_id,"
                " COALESCE(state.last_played_at,state.updated_at,'') AS activity_at "
                " FROM user_item_state state "
                " JOIN library_entities e ON e.id=state.entity_id AND "
                "e.entity_type='episode' "
                " JOIN user_library_access access ON access.user_id=state.user_id "
                "  AND access.library_id=e.library_id "
                " JOIN library_entities season ON season.id=e.parent_id "
                "  AND season.library_id=e.library_id AND season.entity_type='season' "
                " JOIN library_entities series ON series.id=season.parent_id "
                "  AND series.library_id=e.library_id AND series.entity_type='series' "
                " WHERE state.user_id=? AND state.played=1 "
                " ORDER BY COALESCE(state.last_played_at,state.updated_at,'') DESC,"
                " COALESCE(e.season_number,-1) DESC,"
                " COALESCE(e.episode_end_number,e.episode_number,-1) DESC,"
                " COALESCE(e.episode_number,-1) DESC,"
                "e.relative_path COLLATE NOCASE DESC,e.id DESC "
                " LIMIT ?"
                "), ranked_anchors AS ("
                " SELECT completed_episode_sample.*,"
                " ROW_NUMBER() OVER (PARTITION BY series_id ORDER BY activity_at DESC,"
                " COALESCE(anchor_season_number,-1) DESC,"
                " COALESCE(anchor_episode_end_number,anchor_episode_number,-1) DESC,"
                " COALESCE(anchor_episode_number,-1) DESC,"
                "anchor_path COLLATE NOCASE DESC,"
                " anchor_id DESC) AS anchor_rank "
                " FROM completed_episode_sample"
                "), anchors AS ("
                " SELECT anchor_id,library_id,anchor_season_id,anchor_season_number,"
                " anchor_episode_number,anchor_episode_end_number,"
                "series_id,activity_at "
                " FROM ranked_anchors WHERE anchor_rank=1"
                "), ranked_candidate_seasons AS ("
                " SELECT anchors.anchor_id,anchors.library_id,anchors.anchor_season_id,"
                "  anchors.anchor_season_number,anchors.anchor_episode_number,"
                "  anchors.anchor_episode_end_number,anchors.series_id,"
                "anchors.activity_at,"
                "  season.id AS candidate_season_id,"
                "  season.season_number AS candidate_season_number,"
                "  ROW_NUMBER() OVER (PARTITION BY anchors.series_id ORDER BY "
                "   CASE WHEN season.id=anchors.anchor_season_id THEN 0 ELSE 1 END,"
                "   CASE WHEN anchors.anchor_season_number IS NULL "
                "    THEN (season.season_number IS NOT NULL) "
                "    ELSE (season.season_number IS NULL) END,"
                "   season.season_number,season.relative_path COLLATE NOCASE,season.id"
                "  ) AS season_rank "
                " FROM anchors JOIN library_entities season "
                "  ON season.parent_id=anchors.series_id "
                "   AND season.library_id=anchors.library_id AND "
                "season.entity_type='season' "
                " WHERE anchors.anchor_season_number IS NULL "
                "OR season.season_number IS NULL "
                "  OR season.season_number>=anchors.anchor_season_number"
                "), candidate_seasons AS ("
                " SELECT * FROM ranked_candidate_seasons WHERE season_rank<=?"
                "), candidate_ids AS ("
                " SELECT anchors.*,("
                "  SELECT candidate.id FROM candidate_seasons season_choice "
                "  JOIN library_entities candidate "
                "   ON candidate.parent_id=season_choice.candidate_season_id "
                "    AND candidate.library_id=season_choice.library_id "
                "  JOIN user_library_access candidate_access "
                "   ON candidate_access.user_id=? "
                "    AND candidate_access.library_id=candidate.library_id "
                "  LEFT JOIN user_item_state candidate_state "
                "   ON candidate_state.user_id=? AND "
                "candidate_state.entity_id=candidate.id "
                f"{published_join} "
                "  WHERE season_choice.anchor_id=anchors.anchor_id "
                "   AND candidate.entity_type='episode' "
                "   AND (season_choice.candidate_season_number "
                "     IS NOT season_choice.anchor_season_number "
                "    OR (candidate.episode_number IS NOT NULL AND "
                "candidate.episode_number>"
                "     COALESCE(season_choice.anchor_episode_end_number,"
                "      season_choice.anchor_episode_number,-1))) "
                "   AND COALESCE(candidate_state.played,0)=0 "
                f"{published_filter}"
                "  ORDER BY season_choice.season_rank,"
                "(candidate.episode_number IS NULL),"
                "   candidate.episode_number,candidate.relative_path COLLATE NOCASE,"
                "candidate.id "
                "  LIMIT ?"
                " ) AS candidate_id FROM anchors"
                " LIMIT -1"
                "), eligible_candidates AS ("
                " SELECT candidate.id,candidate.library_id,candidate.parent_id,"
                "candidate.entity_type,"
                " candidate.relative_path,candidate.season_number,"
                "candidate.episode_number,"
                " candidate.episode_end_number,candidate.created_at,"
                "candidate.updated_at,"
                " candidate_ids.series_id,candidate_ids.activity_at,"
                " COALESCE(state.position_seconds,0) AS position_seconds "
                " FROM candidate_ids JOIN library_entities candidate "
                "  ON candidate.id=candidate_ids.candidate_id "
                " LEFT JOIN user_item_state state ON state.user_id=? AND "
                "state.entity_id=candidate.id "
                " WHERE candidate_ids.candidate_id IS NOT NULL"
                ") SELECT id,library_id,parent_id,entity_type,"
                "relative_path,season_number,"
                " episode_number,episode_end_number,created_at,updated_at,"
                "series_id,activity_at "
                " FROM eligible_candidates WHERE position_seconds<=0 "
                " ORDER BY activity_at DESC,series_id,id LIMIT ?",
                [
                    user_id,
                    HOME_NEXT_UP_STATE_SAMPLE_LIMIT,
                    HOME_NEXT_UP_SEASON_LIMIT,
                    user_id,
                    user_id,
                    HOME_NEXT_UP_EPISODE_SCAN_LIMIT,
                    user_id,
                    18,
                ],
            )

        context = self._context(user_id)
        rows = (
            context.measure("home_next_up_sql", select_rows)
            if context
            else select_rows()
        )
        ids = [row[0] for row in rows] + [row[10] for row in rows if row[10]]
        self._preload_projected_states(user_id, ids)
        self._preload_projected_metadata(user_id, ids, language)
        series_names: dict[str, str] = {}
        return [
            self._serialize(
                user_id,
                row[:10],
                self.metadata(user_id, row[0], language)["metadata"],
                series_name=self._home_series_name(
                    user_id, language, row[10], series_names
                ),
                language=language,
            )
            for row in rows
        ]

    @_catalog_read
    def home_derived(
        self, user_id: str, language: str, discovery_items: list[dict] | None = None
    ) -> dict:
        allowed = self.allowed_libraries(user_id)
        empty = {
            "myList": [],
            "favoriteMusic": [],
            "recentlyPlayed": [],
            "genreRows": [],
            "audioRows": [],
        }
        if not allowed:
            return empty
        placeholders = ",".join("?" for _ in allowed)
        favorite_rows = self.db.execute(
            "WITH favorite_sample AS ("
            " SELECT entity_id FROM user_item_state WHERE user_id=? AND favorite=1 "
            " ORDER BY updated_at DESC,entity_id LIMIT ?"
            ") SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
            "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
            "FROM favorite_sample sample JOIN library_entities e ON e.id=sample.entity_id "
            f"WHERE e.library_id IN ({placeholders})",
            [user_id, HOME_DEGRADED_CANDIDATE_LIMIT, *sorted(allowed)],
        )
        self._preload_projected_states(user_id, [row[0] for row in favorite_rows])
        self._preload_projected_metadata(
            user_id, [row[0] for row in favorite_rows], language
        )
        my_list = [
            self._serialize(
                user_id,
                row,
                self.metadata(user_id, row[0], language)["metadata"],
                language=language,
            )
            for row in favorite_rows
        ]
        my_list.sort(
            key=lambda value: (str(value.get("name") or "").casefold(), value["id"])
        )

        recent_rows = self.db.execute(
            f"SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at,series.id "
            f"FROM user_item_state s JOIN library_entities e ON e.id=s.entity_id "
            f"LEFT JOIN library_entities season ON e.entity_type='episode' AND season.id=e.parent_id "
            f"LEFT JOIN library_entities series ON series.id=season.parent_id "
            f"WHERE s.user_id=? AND s.entity_id IN (SELECT entity_id FROM user_item_state WHERE user_id=? AND last_played_at IS NOT NULL ORDER BY COALESCE(last_played_at,updated_at) DESC,entity_id LIMIT {HOME_USER_STATE_SAMPLE_LIMIT}) "
            f"AND e.library_id IN ({placeholders}) AND e.entity_type IN ('movie','episode') "
            f"AND s.last_played_at IS NOT NULL AND NOT (s.duration_seconds>0 AND s.position_seconds/s.duration_seconds>=0.02 AND s.position_seconds/s.duration_seconds<0.9) "
            f"ORDER BY s.last_played_at DESC,e.id LIMIT 18",
            [user_id, user_id, *allowed],
        )
        recent_ids = [row[0] for row in recent_rows] + [
            row[10] for row in recent_rows if row[10]
        ]
        self._preload_projected_states(user_id, recent_ids)
        self._preload_projected_metadata(user_id, recent_ids, language)
        series_names: dict[str, str] = {}
        recently_played = [
            self._serialize(
                user_id,
                row[:10],
                self.metadata(user_id, row[0], language)["metadata"],
                series_name=self._home_series_name(
                    user_id, language, row[10], series_names
                ),
                language=language,
            )
            for row in recent_rows
        ]

        music_allowed = {
            library["id"]
            for library in self.libraries(user_id)
            if library["id"] in allowed and library["type"] == "music"
        }
        favorite_music: list[dict] = []
        if music_allowed:
            music_placeholders = ",".join("?" for _ in music_allowed)
            favorite_music_rows = self.db.execute(
                "WITH favorite_sample AS ("
                " SELECT entity_id FROM user_item_state WHERE user_id=? AND favorite=1 "
                " ORDER BY updated_at DESC,entity_id LIMIT ?"
                ") SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
                "e.season_number,e.episode_number,e.episode_end_number,e.created_at,"
                "e.updated_at "
                "FROM favorite_sample sample JOIN library_entities e ON e.id=sample.entity_id "
                f"WHERE e.library_id IN ({music_placeholders}) "
                "AND e.entity_type IN ('artist','release','track')",
                [user_id, HOME_DEGRADED_CANDIDATE_LIMIT, *sorted(music_allowed)],
            )
            if favorite_music_rows:
                self._seed_hydration_rows(user_id, favorite_music_rows, language)
                self._preload_projected_metadata(
                    user_id, [row[0] for row in favorite_music_rows], language
                )
                favorite_music = self._hydrate_rows(
                    user_id, favorite_music_rows, language
                )
                favorite_music.sort(
                    key=lambda value: (
                        str(value.get("name") or "").casefold(),
                        value["id"],
                    )
                )
                favorite_music = favorite_music[:18]

        candidates = discovery_items or self._home_discovery_items(
            user_id, language, allowed
        )
        genre_candidates = [
            item for item in candidates if item.get("type") in {"movie", "series"}
        ]
        genre_names: dict[str, str] = {}
        genre_counts: dict[str, int] = {}
        for item in genre_candidates:
            metadata = item.get("metadata") or {}
            tags = metadata.get("genres") or metadata.get("tags") or []
            item_genres = {
                tag.strip().casefold(): tag.strip()
                for tag in tags
                if isinstance(tag, str) and tag.strip()
            }
            for key, genre in item_genres.items():
                genre_names.setdefault(key, genre)
                genre_counts[key] = genre_counts.get(key, 0) + 1
        genre_rows = []
        for key in sorted(
            genre_counts,
            key=lambda value: (-genre_counts[value], genre_names[value].casefold()),
        )[:3]:
            items = [
                item
                for item in genre_candidates
                if any(
                    isinstance(tag, str) and tag.strip().casefold() == key
                    for tag in (
                        (item.get("metadata") or {}).get("genres")
                        or (item.get("metadata") or {}).get("tags")
                        or []
                    )
                )
            ][:18]
            if items:
                genre_rows.append({"genre": genre_names[key], "items": items})
        return {
            "myList": my_list[:18],
            "favoriteMusic": favorite_music,
            "recentlyPlayed": recently_played,
            "genreRows": genre_rows,
            "audioRows": [],
        }

    def _newly_added_rows(self, library_id: str, entity_type: str) -> list[tuple]:
        if entity_type == "episode":
            return self._newly_added_episode_rows(library_id)
        if self._read_model_ready() and self._has_table("catalog_entity_summary"):
            return self.db.execute(
                "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
                "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
                "FROM catalog_entity_summary s JOIN library_entities e ON e.id=s.entity_id "
                "WHERE s.library_id=? AND s.entity_type=? AND s.media_file_count>0 "
                "ORDER BY s.last_added_sort_ns DESC,s.entity_id LIMIT 18",
                (library_id, entity_type),
            )
        return self.db.execute(
            "WITH recent_files AS ("
            " SELECT entity_id,modified_ns FROM media_files "
            " WHERE role='media' ORDER BY modified_ns DESC,entity_id LIMIT ?"
            ") SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
            "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
            "FROM recent_files f JOIN library_entities e ON e.id=f.entity_id "
            "WHERE e.library_id=? AND e.entity_type=? "
            "GROUP BY e.id ORDER BY MAX(f.modified_ns) DESC,e.id LIMIT 18",
            (HOME_RECENT_FILE_SAMPLE_LIMIT, library_id, entity_type),
        )

    def _newly_added_episode_rows(self, library_id: str) -> list[tuple]:
        """Return the newest episode batch for each of the latest 18 series."""
        columns = (
            "e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
            "e.season_number,e.episode_number,"
            "e.episode_end_number,e.created_at,e.updated_at"
        )
        if self._read_model_ready() and self._has_table("catalog_entity_summary"):
            episode_dates = (
                f"SELECT {columns},"
                "COALESCE(s.last_added_sort_ns,"
                "s.media_last_added_ns,0) AS last_added_ns,"
                "series_entity.id AS series_id "
                "FROM catalog_entity_summary s "
                "JOIN library_entities e ON e.id=s.entity_id "
                "JOIN library_entities season ON season.id=e.parent_id "
                "AND season.entity_type='season' "
                "JOIN library_entities series_entity "
                "ON series_entity.id=season.parent_id "
                "AND series_entity.entity_type='series' "
                "WHERE s.library_id=? AND s.entity_type='episode' "
                "AND s.media_file_count>0"
            )
        else:
            episode_dates = (
                f"SELECT {columns},COALESCE(MAX(f.modified_ns),0) AS last_added_ns,"
                "series_entity.id AS series_id "
                "FROM media_files f "
                "JOIN library_entities e ON e.id=f.entity_id "
                "JOIN library_entities season ON season.id=e.parent_id "
                "AND season.entity_type='season' "
                "JOIN library_entities series_entity "
                "ON series_entity.id=season.parent_id "
                "AND series_entity.entity_type='series' "
                "WHERE f.role='media' AND e.library_id=? AND e.entity_type='episode' "
                "GROUP BY e.id"
            )
        return self.db.execute(
            "WITH episode_dates AS (" + episode_dates + "), latest_series AS ("
            "SELECT series_id,MAX(last_added_ns) AS latest_ns "
            "FROM episode_dates GROUP BY series_id "
            "ORDER BY latest_ns DESC,series_id LIMIT ?"
            ") SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
            "e.season_number,e.episode_number,"
            "e.episode_end_number,e.created_at,e.updated_at "
            "FROM episode_dates e JOIN latest_series s ON s.series_id=e.series_id "
            "WHERE e.last_added_ns>=s.latest_ns-? "
            "ORDER BY s.latest_ns DESC,s.series_id,e.last_added_ns DESC,e.id",
            (
                library_id,
                HOME_NEWLY_ADDED_SERIES_LIMIT,
                HOME_NEWLY_ADDED_BATCH_WINDOW_NS,
            ),
        )

    @_catalog_read
    def home_library(self, user_id: str, language: str, library_id: str) -> dict | None:
        rows = self.home_library_rows(user_id, language, library_id)
        if rows is None:
            return None
        if rows:
            return rows[0]
        library = next(
            (value for value in self.libraries(user_id) if value["id"] == library_id),
            None,
        )
        if library is None:
            return None
        return {
            "libraryId": library["id"],
            "libraryName": library["name"],
            "titleKey": "newlyAddedOn",
            "stackEpisodes": library["type"] == "tv_series",
            "items": [],
        }

    @_catalog_read
    def home_library_rows(
        self, user_id: str, language: str, library_id: str
    ) -> list[dict] | None:
        if library_id not in self.allowed_libraries(user_id):
            return None
        library = next(
            (value for value in self.libraries(user_id) if value["id"] == library_id),
            None,
        )
        if library is None:
            return None
        series_names: dict[str, str] = {}
        rows = []
        newly_added = self._home_library_row(user_id, language, library, series_names)
        if newly_added is not None:
            rows.append(newly_added)
        top_rated = self._home_top_rated_row(user_id, language, library, series_names)
        if top_rated is not None:
            rows.append(top_rated)
        return rows

    def _home_library_row(
        self,
        user_id: str,
        language: str,
        library: dict,
        series_names: dict[str, str] | None = None,
    ) -> dict | None:
        if library["type"] == "music":
            items = self.music_albums(
                user_id,
                language,
                library["id"],
                page=1,
                page_size=18,
                sort_by="added",
                sort_order="descending",
            )["items"]
            if not items:
                return None
            return {
                "libraryId": library["id"],
                "libraryName": library["name"],
                "titleKey": "newlyAddedOn",
                "stackEpisodes": False,
                "variant": "square",
                "items": items[:18],
            }
        if not self._has_table("media_files") or library["type"] not in {
            "movies",
            "tv_series",
        }:
            return None
        entity_type = "movie" if library["type"] == "movies" else "episode"
        series_names = series_names if series_names is not None else {}
        playable_rows = self._newly_added_rows(library["id"], entity_type)
        dates = self._date_values(
            "", {library["id"]}, {row[0] for row in playable_rows}
        )
        self._seed_hydration_rows(user_id, playable_rows, language)
        items = []
        for playable_row in playable_rows:
            episode_series_id = None
            if entity_type == "episode":
                season = self._entity_row(playable_row[2])
                episode_series_id = season[2] if season else None
            items.append(
                self._serialize(
                    user_id,
                    playable_row,
                    self.metadata(user_id, playable_row[0], language)["metadata"],
                    dates=dates.get(playable_row[0]),
                    series_name=self._home_series_name(
                        user_id, language, episode_series_id, series_names
                    ),
                    language=language,
                )
            )
        if entity_type == "movie":
            items.sort(
                key=lambda value: (str(value.get("name") or "").casefold(), value["id"])
            )
            items.sort(key=lambda value: value.get("lastAddedAt") or "", reverse=True)
            items = items[:18]
        if not items:
            return None
        return {
            "libraryId": library["id"],
            "libraryName": library["name"],
            "titleKey": "newlyAddedOn",
            "stackEpisodes": library["type"] == "tv_series",
            "items": items,
        }

    def _home_top_rated_row(
        self,
        user_id: str,
        language: str,
        library: dict,
        series_names: dict[str, str] | None = None,
    ) -> dict | None:
        entity_type = {
            "movies": "movie",
            "tv_series": "series",
            "collection": "collection",
        }.get(library["type"])
        if entity_type is None:
            return None
        series_names = series_names if series_names is not None else {}
        rows: list[tuple] = []
        projection_ready = self._read_model_ready() and self._has_table(
            "catalog_item_projection"
        )
        if projection_ready:
            projection_columns = {
                row[1]
                for row in self.db.execute("PRAGMA table_info(catalog_item_projection)")
            }
            projection_ready = {"rating_sort", "title_sort"} <= projection_columns
        if projection_ready:
            rows = self.db.execute(
                "SELECT e.id,e.library_id,e.parent_id,e.entity_type,e.relative_path,"
                "e.season_number,e.episode_number,e.episode_end_number,e.created_at,e.updated_at "
                "FROM catalog_item_projection p "
                "JOIN library_entities e ON e.id=p.entity_id "
                "WHERE p.locale=? AND p.library_id=? AND p.parent_id IS NULL "
                "AND p.entity_type=? "
                "AND p.rating_sort>0 "
                "ORDER BY p.rating_sort DESC,p.title_sort COLLATE NOCASE ASC,e.id ASC "
                "LIMIT 18",
                (language, library["id"], entity_type),
            )
        else:
            rows = self.db.execute(
                "SELECT id,library_id,parent_id,entity_type,relative_path,season_number,"
                "episode_number,episode_end_number,created_at,updated_at "
                "FROM library_entities WHERE library_id=? AND parent_id IS NULL "
                "AND entity_type=? ORDER BY created_at DESC,id LIMIT ?",
                (library["id"], entity_type, HOME_DEGRADED_CANDIDATE_LIMIT),
            )
        if not rows:
            return None

        self._seed_hydration_rows(user_id, list(rows), language)
        self._preload_projected_metadata(user_id, [row[0] for row in rows], language)
        ranked: list[tuple[float, str, str, tuple, dict]] = []
        for row in rows:
            metadata = self.metadata(user_id, row[0], language)["metadata"]
            try:
                rating = float(metadata.get("communityRating") or 0)
            except (TypeError, ValueError):
                rating = 0.0
            if rating > 0:
                ranked.append(
                    (
                        -rating,
                        str(metadata.get("title") or row[4] or "").casefold(),
                        row[0],
                        row,
                        metadata,
                    )
                )
        ranked.sort(key=lambda value: value[:3])
        items = [
            self._serialize(
                user_id,
                row,
                metadata,
                language=language,
            )
            for _, _, _, row, metadata in ranked[:18]
        ]
        if not items:
            return None
        return {
            "libraryId": library["id"],
            "libraryName": library["name"],
            "titleKey": "topRated",
            "items": items,
        }

    def home(self, user_id: str, language: str) -> dict:
        if not hasattr(self, "_home_cache_lock"):
            self._home_cache_lock = threading.Lock()
            self._home_cache = {}
            self._home_inflight = {}
            self._home_cache_epoch = 0
            self._home_user_epochs = {}
        while True:
            allowed = self.allowed_libraries(user_id)
            generations: list[tuple] = []
            if allowed and self._has_table("catalog_library_summary"):
                placeholders = ",".join("?" for _ in allowed)
                sort_order = self._library_sort_order_sql("l")
                generations = self.db.execute(
                    f"SELECT l.id,COALESCE(p.generation,0),COALESCE({sort_order},0) FROM libraries l LEFT JOIN catalog_library_summary p ON p.library_id=l.id WHERE l.id IN ({placeholders}) ORDER BY l.id",
                    sorted(allowed),
                )
            with self._home_cache_lock:
                epoch = (
                    self._home_cache_epoch,
                    self._home_user_epochs.get(user_id, 0),
                )
                key = (user_id, language, tuple(generations), *epoch)
                cutoff = time.monotonic() - 5.0
                self._home_cache = {
                    cache_key: cached_value
                    for cache_key, cached_value in self._home_cache.items()
                    if cached_value[0] > cutoff
                }
                cached = self._home_cache.get(key)
                if cached:
                    return cached[1]
                event = self._home_inflight.get(key)
                owner = event is None
                if owner:
                    event = threading.Event()
                    self._home_inflight[key] = event
            if not owner:
                event.wait(5.0)
                continue
            try:
                value = self._home_build(user_id, language, allowed)
                with self._home_cache_lock:
                    current_epoch = (
                        self._home_cache_epoch,
                        self._home_user_epochs.get(user_id, 0),
                    )
                    if current_epoch == epoch:
                        self._home_cache = {
                            cache_key: cached_value
                            for cache_key, cached_value in self._home_cache.items()
                            if cache_key[:2] != (user_id, language)
                        }
                        self._home_cache[key] = (time.monotonic(), value)
                        if len(self._home_cache) > 32:
                            oldest = min(
                                self._home_cache,
                                key=lambda cache_key: self._home_cache[cache_key][0],
                            )
                            self._home_cache.pop(oldest, None)
                return value
            finally:
                with self._home_cache_lock:
                    pending = self._home_inflight.get(key)
                    if pending is event:
                        self._home_inflight.pop(key, None)
                        event.set()

    @_catalog_read
    def _home_build(self, user_id: str, language: str, allowed: set[str]) -> dict:
        return self._home_uncached(user_id, language, allowed)

    def _home_uncached(self, user_id: str, language: str, allowed: set[str]) -> dict:
        if not allowed:
            return {
                "latestItems": [],
                "continueWatching": [],
                "nextUp": [],
                "libraryRows": [],
                "myList": [],
                "favoriteMusic": [],
                "recentlyPlayed": [],
                "genreRows": [],
                "audioRows": [],
                "recommendations": [],
            }
        items = self._home_discovery_items(user_id, language, allowed)
        resume = self.home_continue_watching(user_id, language)
        next_up = self.home_next_up(user_id, language)
        recommendations = self.home_recommendations(user_id, language)
        series_names: dict[str, str] = {}
        library_rows = []
        context = self._context(user_id)
        by_library = {
            library["id"]: library
            for library in (
                context.measure("home_libraries", lambda: self.libraries(user_id))
                if context
                else self.libraries(user_id)
            )
        }
        libraries = list(by_library.values())
        for library in libraries:
            row = self._home_library_row(user_id, language, library, series_names)
            if row:
                library_rows.append(row)
            row = self._home_top_rated_row(user_id, language, library, series_names)
            if row:
                library_rows.append(row)
        context = self._context(user_id)
        derived = lambda: self.home_derived(user_id, language, items)
        derived_rows = (
            context.measure("home_derived", derived) if context else derived()
        )
        return {
            "latestItems": items[:25],
            "continueWatching": resume,
            "nextUp": next_up[:18],
            "recommendations": recommendations,
            "libraryRows": library_rows,
            **derived_rows,
        }
