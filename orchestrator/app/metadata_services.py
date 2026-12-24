from __future__ import annotations

import copy
import hashlib
import html
import ipaddress
import json
import os
import re
import socket
import threading
import time
import uuid
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlparse

from app.images import LocalArtworkCache, blurhash_for_image, encode_webp_bytes
from app.language_registry import normalize_language
from app.local_metadata import LOCAL_ARTWORK_NAMES, local_artwork_type
from app.logging_config import get_logger
from app.metadata_domain import (
    ARTWORK_CATEGORIES,
    ARTWORK_CATEGORY_SET,
    clean_music_title,
    fallback_tiers,
    language_family,
    locale_variants,
    nonempty,
    rank_artwork_candidates,
    usable_text,
)
from app.models.metadata import (
    IMAGE_LANGUAGE_SCHEMA,
    MetadataCache,
    MetadataLanguageSettings,
    iso_now,
)
from app.search_scoring import normalize_search_text, search_grams
from app.worker_config import configured_worker_limit

logger = get_logger("metadata")


def _ready_file(path: Path | str | None) -> bool:
    try:
        value = Path(path) if path is not None else None
        return bool(value and value.is_file() and value.stat().st_size > 0)
    except OSError:
        return False


CATALOG_ITEM_PROJECTION_SCHEMA = 2

_LASTFM_READ_MORE_PATTERN = re.compile(
    r"\s*\bread\s+more\s+on\s+last\.fm\b\s*[.!…]?",
    re.IGNORECASE,
)
_LASTFM_ATTRIBUTION_PATTERN = re.compile(
    r"\s*\buser[-\s]+contributed\s+text\s+is\s+available\s+under\s+the\s+"
    r"creative\s+commons\s+by[-\s]+sa\s+license\s*;\s*"
    r"additional\s+terms\s+may\s+apply\s*[.!…]?",
    re.IGNORECASE,
)


def _clean_lastfm_text(value: str) -> str | None:
    text = html.unescape(re.sub(r"<[^>]+>", " ", value))
    text = _LASTFM_READ_MORE_PATTERN.sub(" ", text)
    text = _LASTFM_ATTRIBUTION_PATTERN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip() or None


def _has_lastfm_boilerplate(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = html.unescape(re.sub(r"<[^>]+>", " ", value))
    return bool(
        _LASTFM_READ_MORE_PATTERN.search(text)
        or _LASTFM_ATTRIBUTION_PATTERN.search(text)
    )


def _sanitize_lastfm_payload(payload: dict) -> dict:
    """Remove Last.fm's boilerplate from fresh and legacy cached documents."""
    sanitized = copy.deepcopy(payload)

    def clean(value: str) -> str | None:
        return _clean_lastfm_text(value)

    for key in ("overview", "description"):
        value = sanitized.get(key)
        if isinstance(value, str):
            sanitized[key] = clean(value)
    namespaces = sanitized.get("providers")
    namespace = namespaces.get("lastfm") if isinstance(namespaces, dict) else None
    wiki = namespace.get("wiki") if isinstance(namespace, dict) else None
    if isinstance(wiki, dict):
        for key in ("summary", "content"):
            value = wiki.get(key)
            if isinstance(value, str):
                wiki[key] = clean(value)
    return sanitized


MUSICBRAINZ_NEUTRAL_ENTITY_TYPES = frozenset(
    {"artist", "release", "release_group", "track", "recording", "work"}
)

TEXT_FIELDS = {
    "title",
    "originalTitle",
    "overview",
    "description",
    "status",
    "tags",
    "genres",
    "studios",
    "networks",
    "productionCompanies",
    "people",
    "albumArtist",
    "albumType",
    "albumSecondaryTypes",
    "artists",
    "contributingArtists",
    "tracks",
    "label",
    "album",
    "albumId",
}

FACT_FIELDS = {
    "date",
    "releaseDate",
    "firstAired",
    "lastAired",
    "airTime",
    "runtimeMinutes",
    "durationSeconds",
    "discNumber",
    "trackNumber",
    "seasonNumber",
    "episodeNumber",
    "originalCountry",
    "year",
    "originalLanguage",
    "communityRating",
    "criticRating",
    "provider",
    "providerId",
    "ids",
    "children",
    "trailers",
}

MUSIC_ENTITY_TYPES = frozenset({"artist", "release", "track"})
MUSIC_PROJECTION_FIELDS = (TEXT_FIELDS | FACT_FIELDS) - {"trailers"}
MUSIC_CREDIT_FIELDS = frozenset({"albumArtist", "artists", "contributingArtists"})
MUSIC_CREDIT_LIST_FIELDS = frozenset({"artists", "contributingArtists"})

PROVIDER_PRIORITIES = {
    "series": ["local", "tvdb", "tmdb"],
    "season": ["local", "tvdb", "tmdb"],
    "episode": ["local", "tvdb", "tmdb"],
    "movie": ["local", "tmdb", "tvdb"],
    "collection": ["local", "tvdb", "tmdb"],
    "artist": ["local", "musicbrainz", "lastfm"],
    "release": ["local", "musicbrainz", "lastfm"],
    "track": ["local", "musicbrainz", "lastfm"],
}

_fetch_activity_lock = threading.Lock()
_active_fetches = 0
_metadata_fetch_slots = threading.BoundedSemaphore(
    configured_worker_limit("METADATA_FETCH_WORKERS", 64, default=12)
)


def active_metadata_fetches() -> int:
    with _fetch_activity_lock:
        return _active_fetches


@contextmanager
def metadata_fetch_activity():
    global _active_fetches
    with _fetch_activity_lock:
        _active_fetches += 1
    try:
        yield
    finally:
        with _fetch_activity_lock:
            _active_fetches -= 1


def metadata_task_results(tasks, work, should_terminate=None, max_workers=None):
    """Run metadata I/O concurrently without creating an unbounded future queue."""
    should_terminate = should_terminate or (lambda: False)
    workers = (
        configured_worker_limit("METADATA_FETCH_WORKERS", 64, default=12)
        if max_workers is None
        else max(1, min(64, max_workers))
    )
    iterator = iter(tasks)

    def admitted_work(task):
        with _metadata_fetch_slots:
            return work(task)

    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="zenstream-metadata-fetch"
    ) as executor:
        while True:
            if should_terminate():
                return
            batch = []
            for _ in range(workers * 4):
                try:
                    task = next(iterator)
                except StopIteration:
                    break
                batch.append((task, executor.submit(admitted_work, task)))
            if not batch:
                return
            by_future = {future: task for task, future in batch}
            for future in as_completed(by_future):
                if should_terminate():
                    for pending in by_future:
                        pending.cancel()
                    return
                task = by_future[future]
                try:
                    yield task, future.result(), None
                except Exception as error:
                    yield task, None, error


class MetadataAssetExecutor:
    STATE_RETENTION_SECONDS = 15 * 60
    MAX_STATE_ENTRIES = 4096
    MAX_PENDING = 256

    def __init__(self, max_workers: int | None = None):
        self.max_workers = (
            configured_worker_limit("METADATA_ASSET_WORKERS", 64, default=12)
            if max_workers is None
            else max(1, min(64, max_workers))
        )
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="zenstream-metadata-assets",
        )
        self._lock = threading.RLock()
        self._pending: dict[tuple, Future] = {}
        self._states: dict[tuple, str] = {}
        self._state_times: dict[tuple, float] = {}
        self._pending_capacity = threading.BoundedSemaphore(self.MAX_PENDING)
        self._submitted_count = 0
        self._coalesced_count = 0
        self._completed_count = 0

    def _prune_states_locked(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        cutoff = current - self.STATE_RETENTION_SECONDS
        stale = [
            key
            for key, updated in self._state_times.items()
            if updated < cutoff and key not in self._pending
        ]
        for key in stale:
            self._state_times.pop(key, None)
            self._states.pop(key, None)
        if len(self._states) > self.MAX_STATE_ENTRIES:
            candidates = sorted(
                (
                    updated,
                    key,
                )
                for key, updated in self._state_times.items()
                if key not in self._pending
            )
            for _updated, key in candidates[
                : max(0, len(self._states) - self.MAX_STATE_ENTRIES)
            ]:
                self._state_times.pop(key, None)
                self._states.pop(key, None)

    def _submit_future_locked(self, key: tuple, work) -> Future:
        self._states[key] = "pending"
        self._state_times[key] = time.monotonic()
        self._submitted_count += 1

        try:
            future = self._executor.submit(work)
        except BaseException:
            self._states.pop(key, None)
            self._state_times.pop(key, None)
            self._pending_capacity.release()
            raise
        self._pending[key] = future

        def finished(done: Future) -> None:
            state = "complete"
            try:
                done.result()
            except Exception as error:
                state = "failed"
                logger.warning("metadata asset work failed key=%s error=%s", key, error)
            with self._lock:
                self._states[key] = state
                self._state_times[key] = time.monotonic()
                self._pending.pop(key, None)
                self._completed_count += 1
                self._prune_states_locked()
                self._pending_capacity.release()

        future.add_done_callback(finished)
        return future

    def submit_future(self, key: tuple, work) -> Future:
        with self._lock:
            self._prune_states_locked()
            current = self._pending.get(key)
            if current is not None and not current.done():
                self._coalesced_count += 1
                return current
        self._pending_capacity.acquire()
        with self._lock:
            self._prune_states_locked()
            current = self._pending.get(key)
            if current is not None and not current.done():
                self._coalesced_count += 1
                self._pending_capacity.release()
                return current
            return self._submit_future_locked(key, work)

    def try_submit_future(self, key: tuple, work) -> Future | None:
        """Submit work without waiting for the bounded asset queue."""
        with self._lock:
            self._prune_states_locked()
            current = self._pending.get(key)
            if current is not None and not current.done():
                self._coalesced_count += 1
                return current
        if not self._pending_capacity.acquire(blocking=False):
            return None
        with self._lock:
            self._prune_states_locked()
            current = self._pending.get(key)
            if current is not None and not current.done():
                self._coalesced_count += 1
                self._pending_capacity.release()
                return current
            return self._submit_future_locked(key, work)

    def submit(self, key: tuple, work) -> str:
        self.submit_future(key, work)
        return "pending"

    def submit_once(self, key: tuple, work, *, blocking: bool = True) -> str | None:
        """Submit read-triggered repair work once during the state window."""
        with self._lock:
            self._prune_states_locked()
            current = self._pending.get(key)
            if current is not None and not current.done():
                self._coalesced_count += 1
                return "pending"
            state = self._states.get(key)
            if state in {"pending", "complete", "failed"}:
                self._coalesced_count += 1
                return state
        if not self._pending_capacity.acquire(blocking=blocking):
            return None
        with self._lock:
            self._prune_states_locked()
            current = self._pending.get(key)
            if current is not None and not current.done():
                self._coalesced_count += 1
                self._pending_capacity.release()
                return "pending"
            state = self._states.get(key)
            if state in {"pending", "complete", "failed"}:
                self._coalesced_count += 1
                self._pending_capacity.release()
                return state
            self._submit_future_locked(key, work)
            return "pending"

    def submit_wait(self, key: tuple, work):
        return self.submit_future(key, work).result()

    def drain(self, timeout: float | None = None) -> None:
        with self._lock:
            futures = list(self._pending.values())
        if futures:
            wait(futures, timeout=timeout)

    def shutdown(self, wait_timeout: float = 5) -> None:
        self.drain(wait_timeout)
        self._executor.shutdown(wait=False, cancel_futures=True)

    def state(self, key: tuple) -> str | None:
        with self._lock:
            self._prune_states_locked()
            return self._states.get(key)

    def diagnostics(self) -> dict[str, int]:
        with self._lock:
            return {
                "submitted": self._submitted_count,
                "coalesced": self._coalesced_count,
                "completed": self._completed_count,
                "pending": len(self._pending),
            }

    def prune(self) -> None:
        with self._lock:
            self._prune_states_locked()


asset_executor = MetadataAssetExecutor()


def _canonical_metadata_language(value: object) -> str | None:
    if not str(value or "").strip():
        return None
    try:
        return normalize_language(value, allow_unsupported=True)
    except ValueError:
        return None


def _usable_projection_value(value) -> bool:
    return value is not None and value != "" and value != [] and value != {}


def merge_music_projection_fallback(
    projected: dict, resolved: dict
) -> tuple[dict, bool]:
    """Hydrate a music projection from the canonical locale resolver."""
    value = _sanitize_lastfm_payload(projected)
    changed = value != projected
    if not isinstance(resolved, dict):
        return value, changed
    for field in MUSIC_PROJECTION_FIELDS:
        candidate = resolved.get(field)
        if not usable_text(field, candidate):
            continue
        selected = candidate
        if field in MUSIC_CREDIT_LIST_FIELDS:
            existing = value.get(field)
            if _music_credit_quality(existing) > _music_credit_quality(candidate):
                selected = existing
        if value.get(field) != selected:
            value[field] = copy.deepcopy(selected)
            changed = True
    return value, changed


def _music_credit_quality(value: object) -> tuple[int, int, int]:
    """Rank ordered credit lists by atomic entries and retained identity data."""
    if not isinstance(value, list):
        return (0, 0, 0)
    atomic_count = 0
    identified_count = 0
    joined_count = 0
    for credit in value:
        if isinstance(credit, dict):
            name = credit.get("name") or credit.get("title")
            if not str(name or "").strip():
                continue
            atomic_count += 1
            if credit.get("id") or credit.get("providerId"):
                identified_count += 1
            if "joinPhrase" in credit or "joinphrase" in credit:
                joined_count += 1
        elif str(credit or "").strip():
            atomic_count += 1
    return (atomic_count, identified_count, joined_count)


def _music_tag_union(
    payloads: dict[tuple[str, str], dict],
    providers: list[str],
    tiers: list[str],
    available: set[str],
) -> list[str]:
    """Merge music tags while keeping provider order and removing duplicates."""
    result: list[str] = []
    seen: set[str] = set()
    for provider in providers:
        selected = None
        for tier in tiers:
            for locale in locale_variants(tier, available):
                value = payloads.get((provider, locale), {}).get("tags")
                if _usable_projection_value(value):
                    selected = value
                    break
            if selected is not None:
                break
        values = selected if isinstance(selected, list) else [selected]
        for value in values:
            if isinstance(value, dict):
                value = value.get("name")
            value = str(value or "").strip()
            key = value.casefold()
            if value and key not in seen:
                seen.add(key)
                result.append(value)
    return result


def _asset_version(local_path: object, fallback: object) -> str:
    """Return a content-derived version for immutable authenticated assets."""
    digest = hashlib.sha256()
    try:
        with open(str(local_path), "rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()[:12]
    except (OSError, TypeError, ValueError):
        return hashlib.sha256(str(fallback or "").encode("utf-8")).hexdigest()[:12]


class MetadataSearchProjection:
    """Project cached titles into the transactional catalog search index."""

    def __init__(self, db):
        self.db = db

    @staticmethod
    def _delete_legacy_search_rows(
        cursor,
        tables: set[str],
        entity_id: str,
        locale: str | None = None,
    ) -> None:
        """Delete legacy FTS rows through the indexed row-id shadow table."""
        if "catalog_search" not in tables:
            return
        if "catalog_search_row_lookup" not in tables:
            if locale is None:
                cursor.execute(
                    "DELETE FROM catalog_search WHERE entity_id=?", (entity_id,)
                )
            else:
                cursor.execute(
                    "DELETE FROM catalog_search WHERE entity_id=? AND locale=?",
                    (entity_id, locale),
                )
            return
        query = "SELECT search_rowid FROM catalog_search_row_lookup WHERE entity_id=?"
        params: tuple[object, ...] = (entity_id,)
        if locale is not None:
            query += " AND locale=?"
            params += (locale,)
        rowids = [row[0] for row in cursor.execute(query, params).fetchall()]
        if rowids:
            cursor.executemany(
                "DELETE FROM catalog_search WHERE rowid=?",
                [(rowid,) for rowid in rowids],
            )
        if locale is None:
            cursor.execute(
                "DELETE FROM catalog_search_row_lookup WHERE entity_id=?",
                (entity_id,),
            )
        else:
            cursor.execute(
                "DELETE FROM catalog_search_row_lookup WHERE entity_id=? AND locale=?",
                (entity_id, locale),
            )

    @staticmethod
    def _insert_legacy_search_row(
        cursor,
        tables: set[str],
        entity_id: str,
        library_id: str,
        locale: str,
        title: str,
    ) -> None:
        cursor.execute(
            "INSERT INTO catalog_search(entity_id,library_id,locale,title) "
            "VALUES(?,?,?,?)",
            (entity_id, library_id, locale, title),
        )
        if "catalog_search_row_lookup" in tables:
            cursor.execute(
                "INSERT OR REPLACE INTO catalog_search_row_lookup(entity_id,locale,search_rowid) "
                "VALUES(?,?,?)",
                (entity_id, locale, cursor.lastrowid),
            )

    def _music_track_context(self, entity_id: str, locale: str) -> dict:
        """Return the validated parent-release context for one track.

        A MusicBrainz recording is intentionally reusable across releases. Its
        normalized document may therefore contain a ``first_release`` value
        that is unrelated to this catalog track. The catalog relationship is
        authoritative here: only the track's release parent can provide its
        album identity.
        """
        rows = self.db.execute(
            "SELECT parent_id,entity_type FROM library_entities WHERE id=?",
            (entity_id,),
        )
        if not rows or rows[0][1] != "track":
            return {}
        if not rows[0][0]:
            # A legacy/orphan track still needs its recording-level album
            # fields cleared; the recording document cannot establish a
            # release relationship on its own.
            return {"unresolved": True}
        parent_id = str(rows[0][0])
        parent_rows = self.db.execute(
            "SELECT entity_type FROM library_entities WHERE id=?",
            (parent_id,),
        )
        if not parent_rows or parent_rows[0][0] != "release":
            return {"unresolved": True}
        release_ids = self.db.execute(
            "SELECT provider_id FROM entity_provider_ids "
            "WHERE entity_id=? AND provider='musicbrainz' "
            "AND identifier_type='release' "
            "ORDER BY is_primary DESC,provider_id LIMIT 1",
            (parent_id,),
        )
        release_id = str(release_ids[0][0]) if release_ids else None
        title = None
        projection_rows = (
            self.db.execute(
                "SELECT payload FROM catalog_item_projection WHERE entity_id=? AND locale=?",
                (parent_id, locale),
            )
            if self._has_table("catalog_item_projection")
            else []
        )
        if projection_rows:
            try:
                parent_payload = json.loads(projection_rows[0][0] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                parent_payload = {}
            if isinstance(parent_payload, dict):
                title = parent_payload.get("title") or parent_payload.get("album")
        if not title and self._has_table("metadata_cache"):
            cache_rows = self.db.execute(
                "SELECT payload FROM metadata_cache WHERE provider='local' "
                "AND entity_type='release' AND provider_id=? AND locale IN (?, '') ORDER BY "
                "CASE WHEN locale=? THEN 0 ELSE 1 END,rowid DESC LIMIT 10",
                (parent_id, locale, locale),
            )
            # Local cache rows are keyed by the entity UUID. Provider rows are
            # keyed by their release ID, so inspect both only after the
            # parent identity has been validated.
            provider_cache_rows = (
                self.db.execute(
                    "SELECT payload FROM metadata_cache WHERE entity_type='release' "
                    "AND provider='musicbrainz' AND provider_id=? "
                    "AND locale IN (?, '') ORDER BY rowid DESC LIMIT 10",
                    (release_id, locale),
                )
                if release_id
                else []
            )
            for encoded in [row[0] for row in cache_rows] + [
                row[0] for row in provider_cache_rows
            ]:
                try:
                    value = json.loads(encoded or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if isinstance(value, dict) and (
                    value.get("title") or value.get("album")
                ):
                    title = value.get("title") or value.get("album")
                    break
        result = {"parentId": parent_id}
        if release_id:
            result["albumId"] = release_id
        if title:
            result["album"] = title
        return result

    def _music_track_context_batch(
        self, entity_ids: Iterable[str], locale: str
    ) -> dict[str, dict]:
        """Resolve release context for many tracks with bounded reads."""
        ids = list(dict.fromkeys(str(value) for value in entity_ids if value))
        if not ids:
            return {}
        contexts: dict[str, dict] = {}
        for offset in range(0, len(ids), 500):
            chunk = ids[offset : offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.db.execute(
                "SELECT track.id,track.parent_id,release.entity_type,"
                "(SELECT provider_id FROM entity_provider_ids WHERE entity_id=track.parent_id "
                "AND provider='musicbrainz' AND identifier_type='release' "
                "ORDER BY is_primary DESC,provider_id LIMIT 1) "
                "FROM library_entities track LEFT JOIN library_entities release "
                "ON release.id=track.parent_id "
                f"WHERE track.id IN ({placeholders}) AND track.entity_type='track'",
                chunk,
            )
            rows_by_id = {str(row[0]): row for row in rows}
            parent_ids = [str(row[1]) for row in rows if row[1] and row[2] == "release"]
            parent_ids = list(dict.fromkeys(parent_ids))
            release_ids = {
                str(row[3]): str(row[1])
                for row in rows
                if row[1] and row[2] == "release" and row[3]
            }
            payloads = {}
            if parent_ids and self._has_table("catalog_item_projection"):
                parent_placeholders = ",".join("?" for _ in parent_ids)
                payloads = {
                    str(row[0]): row[1]
                    for row in self.db.execute(
                        "SELECT entity_id,payload FROM catalog_item_projection "
                        f"WHERE entity_id IN ({parent_placeholders}) AND locale=?",
                        [*parent_ids, locale],
                    )
                }

            titles: dict[str, str] = {}
            for parent_id, encoded in payloads.items():
                try:
                    value = json.loads(encoded or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    value = {}
                if isinstance(value, dict):
                    title = value.get("title") or value.get("album")
                    if title:
                        titles[parent_id] = title

            missing_parents = [
                parent_id for parent_id in parent_ids if parent_id not in titles
            ]
            if missing_parents and self._has_table("metadata_cache"):
                parent_placeholders = ",".join("?" for _ in missing_parents)
                cache_rows = self.db.execute(
                    "SELECT provider_id,payload,provider FROM metadata_cache "
                    "WHERE entity_type='release' AND provider='local' "
                    f"AND provider_id IN ({parent_placeholders}) AND locale IN (?, '') "
                    "ORDER BY CASE WHEN locale=? THEN 0 ELSE 1 END,rowid DESC",
                    [*missing_parents, locale, locale],
                )
                for parent_id, encoded, _provider in cache_rows:
                    if parent_id in titles:
                        continue
                    try:
                        value = json.loads(encoded or "{}")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        value = {}
                    if isinstance(value, dict):
                        title = value.get("title") or value.get("album")
                        if title:
                            titles[str(parent_id)] = title
                missing_provider_ids = [
                    provider_id
                    for provider_id, parent_id in release_ids.items()
                    if parent_id not in titles
                ]
                if missing_provider_ids:
                    provider_placeholders = ",".join("?" for _ in missing_provider_ids)
                    provider_rows = self.db.execute(
                        "SELECT provider_id,payload FROM metadata_cache "
                        "WHERE entity_type='release' AND provider='musicbrainz' "
                        f"AND provider_id IN ({provider_placeholders}) AND locale IN (?, '') "
                        "ORDER BY CASE WHEN locale=? THEN 0 ELSE 1 END,rowid DESC",
                        [*missing_provider_ids, locale, locale],
                    )
                    provider_parent_ids = {
                        provider_id: parent_id
                        for provider_id, parent_id in release_ids.items()
                    }
                    for provider_id, encoded in provider_rows:
                        parent_id = provider_parent_ids.get(str(provider_id))
                        if not parent_id or parent_id in titles:
                            continue
                        try:
                            value = json.loads(encoded or "{}")
                        except (TypeError, ValueError, json.JSONDecodeError):
                            value = {}
                        if isinstance(value, dict):
                            title = value.get("title") or value.get("album")
                            if title:
                                titles[parent_id] = title

            for entity_id in chunk:
                row = rows_by_id.get(entity_id)
                if row is None:
                    continue
                if not row[1] or row[2] != "release":
                    contexts[entity_id] = {"unresolved": True}
                    continue
                parent_id = str(row[1])
                result = {"parentId": parent_id}
                if row[3]:
                    result["albumId"] = str(row[3])
                if titles.get(parent_id):
                    result["album"] = titles[parent_id]
                contexts[entity_id] = result
        return contexts

    def _has_table(self, name: str) -> bool:
        return bool(
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            )
        )

    def _apply_music_track_context(
        self, entity_id: str, locale: str, merged: dict, local_fields: set[str]
    ) -> None:
        context = self._music_track_context(entity_id, locale)
        if not context:
            return
        # albumId is a structural relationship, never a recording document
        # field. A missing validated release identity is represented by an
        # omitted albumId rather than an arbitrary first release.
        if context.get("albumId"):
            merged["albumId"] = context["albumId"]
        else:
            merged.pop("albumId", None)
        if "album" not in local_fields:
            if context.get("album"):
                merged["album"] = context["album"]
            else:
                merged.pop("album", None)

    def _ready_artwork(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        images: list[dict],
        locale: str,
        image_type: str,
        original: str | None,
        columns: set[str],
    ) -> tuple[dict, tuple] | None:
        """Return the first provider-ordered candidate with a ready file."""
        prefer_no_language_for_backdrop = (
            MetadataLanguageSettings().prefer_no_language_for_backdrop()
        )
        for candidate in rank_artwork_candidates(
            images,
            locale,
            image_type,
            original,
            [provider],
            include_english=any(
                language_family(value) == "en"
                for value in MetadataLanguageSettings().get()
            ),
            prefer_no_language_for_backdrop=prefer_no_language_for_backdrop,
        ):
            path_column = "local_path" in columns
            selected = self.db.execute(
                "SELECT "
                + ("local_path" if path_column else "NULL")
                + (",blur_hash" if "blur_hash" in columns else ",NULL")
                + (",fetched_at" if "fetched_at" in columns else ",NULL")
                + " FROM metadata_images WHERE provider=? AND entity_type=? "
                "AND provider_id=? AND image_type=? AND image_url=? "
                + ("AND local_path IS NOT NULL " if path_column else "")
                + "LIMIT 1",
                (
                    provider,
                    entity_type,
                    provider_id,
                    image_type,
                    candidate.get("url"),
                ),
            )
            if not selected:
                continue
            row = selected[0]
            if path_column and not _ready_file(row[0]):
                continue
            return candidate, row
        return None

    def _global_ready_artwork(
        self,
        entity_id: str,
        entity_type: str,
        locale: str,
        payload: dict,
        provider_ids: list[dict],
        current_provider: str | None = None,
    ) -> dict[str, tuple[dict, tuple, str]]:
        """Resolve ready artwork across all provider identities in one pass."""
        reader = MetadataReadService(self.db)
        has_cache = bool(
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata_cache'"
            )
        )
        raw = (
            reader.resolve_raw(entity_type, provider_ids, locale, entity_id=entity_id)
            if has_cache
            else {}
        )
        images = list(raw.get("images") or [])
        current_images = payload.get("images") if isinstance(payload, dict) else None
        if isinstance(current_images, list):
            images.extend(
                (
                    {
                        **image,
                        "provider": image.get("provider") or current_provider,
                    }
                    if isinstance(image, dict)
                    else image
                )
                for image in current_images
            )
        original = raw.get("originalLanguage") or payload.get("originalLanguage")
        result: dict[str, tuple[dict, tuple, str]] = {}
        has_selection = bool(
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_artwork_selection'"
            )
        )
        existing = (
            self.db.execute(
                "SELECT s.image_type,s.provider,s.local_path,s.blur_hash,s.version "
                "FROM catalog_artwork_selection s WHERE s.entity_id=? AND s.locale=?",
                (entity_id, locale),
            )
            if has_selection
            else []
        )
        for image_type, selected_provider, local_path, blur_hash, version in existing:
            if image_type not in ARTWORK_CATEGORIES or not _ready_file(local_path):
                continue
            provider_id = next(
                (
                    str(identity.get("id"))
                    for identity in provider_ids
                    if identity.get("provider") == selected_provider
                ),
                None,
            )
            if not provider_id:
                continue
            selected = self.db.execute(
                "SELECT image_url FROM metadata_images WHERE provider=? AND "
                "entity_type=? AND provider_id=? AND image_type=? AND local_path=? "
                "ORDER BY rowid DESC LIMIT 1",
                (selected_provider, entity_type, provider_id, image_type, local_path),
            )
            if selected:
                result[image_type] = (
                    {
                        "type": image_type,
                        "url": selected[0][0],
                        "language": locale,
                        "provider": selected_provider,
                    },
                    (local_path, blur_hash, None),
                    selected_provider,
                )
        for image_type in ARTWORK_CATEGORIES:
            if (
                image_type in result
                and not raw.get("images")
                and current_provider != result[image_type][2]
            ):
                continue
            choice = reader.ready_artwork(
                entity_type,
                provider_ids,
                images,
                locale,
                image_type,
                original,
                reader.providers(entity_type),
                entity_id=entity_id,
            )
            if not choice:
                continue
            provider = str(choice.get("provider") or "")
            if provider == "screen_extractor":
                generated_path = choice.get("localPath")
                if generated_path and _ready_file(generated_path):
                    result[image_type] = (
                        choice,
                        (generated_path, choice.get("blurHash"), None),
                        provider,
                    )
                continue
            provider_id = next(
                (
                    str(identity.get("id"))
                    for identity in provider_ids
                    if identity.get("provider") == provider
                ),
                None,
            )
            if not provider_id:
                continue
            rows = self.db.execute(
                "SELECT local_path,blur_hash,fetched_at FROM metadata_images "
                "WHERE provider=? AND entity_type=? AND provider_id=? "
                "AND image_type=? AND image_url=? AND local_path IS NOT NULL "
                "ORDER BY rowid DESC LIMIT 1",
                (provider, entity_type, provider_id, image_type, choice.get("url")),
            )
            if rows and _ready_file(rows[0][0]):
                result[image_type] = (choice, rows[0], provider)
        return result

    def reproject_entity_artwork(
        self, entity_id: str, locales: Iterable[str] | None = None
    ) -> int:
        """Rebuild cached artwork selections for one entity.

        Scanner and metadata-repair paths can create a Screen Extractor file
        after the catalog projection has already been written.  The normal
        provider projection is not invoked for that language-neutral asset,
        so keep this small, idempotent repair at the entity boundary.
        """
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "catalog_artwork_selection" not in tables:
            return 0
        entity_rows = self.db.execute(
            "SELECT library_id,parent_id,entity_type FROM library_entities WHERE id=?",
            (entity_id,),
        )
        if not entity_rows:
            return 0
        library_id, parent_id, entity_type = entity_rows[0]
        if entity_type not in {
            "movie",
            "series",
            "season",
            "episode",
            "artist",
            "release",
            "track",
        }:
            return 0
        configured = list(locales or MetadataLanguageSettings().get()) or ["en"]
        identities = [
            {"provider": row[0], "id": str(row[1])}
            for row in self.db.execute(
                "SELECT provider,provider_id FROM entity_provider_ids WHERE entity_id=?",
                (entity_id,),
            )
        ]
        reader = MetadataReadService(self.db)
        local_cache = LocalArtworkCache(self.db)
        projection_exists = "catalog_item_projection" in tables
        selection_columns = {
            row[1]
            for row in self.db.execute("PRAGMA table_info(catalog_artwork_selection)")
        }
        if not {"provider", "local_path", "blur_hash", "version"}.issubset(
            selection_columns
        ):
            return 0

        def local_choice(image_type: str) -> dict | None:
            if "media_files" not in tables:
                return None
            columns = {
                row[1] for row in self.db.execute("PRAGMA table_info(media_files)")
            }
            if "quick_fingerprint" not in columns:
                return None
            blur_field = ",image_blur_hash" if "image_blur_hash" in columns else ",NULL"
            for relative_path, fingerprint, blur_hash in self.db.execute(
                "SELECT relative_path,quick_fingerprint"
                + blur_field
                + " FROM media_files WHERE entity_id=? AND role='image' "
                "ORDER BY relative_path COLLATE NOCASE",
                (entity_id,),
            ):
                stem = Path(relative_path or "").stem.casefold()
                if local_artwork_type(stem) != image_type or not fingerprint:
                    continue
                path = local_cache.path(str(fingerprint))
                if path and _ready_file(path):
                    return {
                        "provider": "local",
                        "localPath": str(path),
                        "version": str(fingerprint)[:12],
                        "blurHash": blur_hash,
                        "language": None,
                    }
            return None

        changed = 0
        for locale in configured:
            payload_rows = (
                self.db.execute(
                    "SELECT payload FROM catalog_item_projection WHERE entity_id=? AND locale=?",
                    (entity_id, locale),
                )
                if projection_exists
                else []
            )
            original_text = payload_rows[0][0] if payload_rows else None
            try:
                payload = json.loads(payload_rows[0][0]) if payload_rows else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            original_payload = copy.deepcopy(payload)
            images = payload.get("images")
            images = dict(images) if isinstance(images, dict) else {}
            owners = payload.get("_catalogArtworkProviders")
            owners = dict(owners) if isinstance(owners, dict) else {}
            fallbacks = payload.get("_catalogArtworkFallbacks")
            fallbacks = dict(fallbacks) if isinstance(fallbacks, dict) else {}
            raw = reader.resolve_raw(
                entity_type, identities, locale, entity_id=entity_id
            )
            existing_rows = self.db.execute(
                "SELECT image_type,provider,local_path,blur_hash,version "
                "FROM catalog_artwork_selection WHERE entity_id=? AND locale=?",
                (entity_id, locale),
            )
            existing = {row[0]: row[1:] for row in existing_rows}
            selection_rows = []
            for image_type in ARTWORK_CATEGORIES:
                choice = local_choice(image_type)
                if choice is None:
                    choice = reader.ready_artwork(
                        entity_type,
                        identities,
                        raw.get("images", []),
                        locale,
                        image_type,
                        raw.get("originalLanguage"),
                        reader.providers(entity_type),
                        entity_id=entity_id,
                    )
                selected = None
                if choice:
                    provider = str(choice.get("provider") or "")
                    path = choice.get("localPath")
                    if provider not in ("local", "screen_extractor"):
                        provider_id = next(
                            (
                                identity["id"]
                                for identity in identities
                                if identity.get("provider") == provider
                            ),
                            None,
                        )
                        if provider_id and choice.get("url"):
                            rows = self.db.execute(
                                "SELECT local_path,blur_hash FROM metadata_images "
                                "WHERE provider=? AND entity_type=? AND provider_id=? "
                                "AND image_type=? AND image_url=? AND local_path IS NOT NULL "
                                "ORDER BY rowid DESC LIMIT 1",
                                (
                                    provider,
                                    entity_type,
                                    provider_id,
                                    image_type,
                                    choice["url"],
                                ),
                            )
                            if rows:
                                path, blur_hash = rows[0]
                                selected = (
                                    provider,
                                    path,
                                    blur_hash,
                                    _asset_version(path, choice["url"]),
                                )
                    elif path:
                        selected = (
                            provider,
                            path,
                            choice.get("blurHash"),
                            choice.get("version") or _asset_version(path, path),
                        )
                    if selected and not _ready_file(selected[1]):
                        selected = None
                if selected is None:
                    prior = existing.get(image_type)
                    if (
                        prior
                        and prior[0] != "screen_extractor"
                        and _ready_file(prior[1])
                    ):
                        selected = (
                            prior[0],
                            prior[1],
                            prior[2],
                            prior[3] or _asset_version(prior[1], prior[1]),
                        )
                if selected is None:
                    if owners.get(image_type) in {"screen_extractor", "local"}:
                        images.pop(image_type, None)
                        owners.pop(image_type, None)
                    continue
                provider, path, blur_hash, version = selected
                if (
                    image_type != "Logo"
                    and images.get(image_type)
                    and owners.get(image_type)
                    not in {provider, "local", "screen_extractor"}
                ):
                    fallbacks.setdefault(
                        image_type,
                        {
                            "image": images[image_type],
                            "provider": owners.get(image_type),
                        },
                    )
                projected = {
                    "url": f"/api/catalog/items/{entity_id}/images/{image_type}?language={locale}&v={version}",
                    "language": choice.get("language")
                    if choice and provider not in {"local", "screen_extractor"}
                    else None,
                    "width": (choice or {}).get("width") or 0,
                    "height": (choice or {}).get("height") or 0,
                }
                if image_type != "Logo" and blur_hash:
                    projected["blurHash"] = blur_hash
                images[image_type] = projected
                owners[image_type] = provider
                selection_rows.append(
                    (entity_id, locale, image_type, provider, path, blur_hash, version)
                )
            if projection_exists:
                payload["images"] = images
                payload["_catalogArtworkProviders"] = owners
                payload["_catalogArtworkFallbacks"] = fallbacks
                selection_values = {row[2]: tuple(row[3:]) for row in selection_rows}
                existing_values = {
                    image_type: tuple(row) for image_type, row in existing.items()
                }
                if payload == original_payload and selection_values == existing_values:
                    continue
                with self.db.transaction() as cursor:
                    current_payload = cursor.execute(
                        "SELECT payload FROM catalog_item_projection "
                        "WHERE entity_id=? AND locale=?",
                        (entity_id, locale),
                    ).fetchone()
                    if not current_payload or current_payload[0] != original_text:
                        continue
                    current_selection_rows = cursor.execute(
                        "SELECT image_type,provider,local_path,blur_hash,version "
                        "FROM catalog_artwork_selection WHERE entity_id=? AND locale=?",
                        (entity_id, locale),
                    ).fetchall()
                    current_selection_values = {
                        row[0]: tuple(row[1:]) for row in current_selection_rows
                    }
                    if current_selection_values != existing_values:
                        continue
                    cursor.execute(
                        "UPDATE catalog_item_projection SET payload=?,updated_at=CURRENT_TIMESTAMP "
                        "WHERE entity_id=? AND locale=? AND payload=?",
                        (
                            json.dumps(payload, ensure_ascii=False),
                            entity_id,
                            locale,
                            original_text,
                        ),
                    )
                    cursor.execute(
                        "DELETE FROM catalog_artwork_selection WHERE entity_id=? AND locale=?",
                        (entity_id, locale),
                    )
                    cursor.executemany(
                        "INSERT INTO catalog_artwork_selection(entity_id,locale,image_type,provider,local_path,blur_hash,version,updated_at) VALUES(?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",
                        selection_rows,
                    )
            changed += 1
        return changed

    def project(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        payload: dict,
        *,
        preserve_artwork: set[str] | None = None,
        replace_metadata: bool = False,
        target_entity_id: str | None = None,
    ) -> None:
        if provider == "lastfm" and isinstance(payload, dict):
            payload = _sanitize_lastfm_payload(payload)
        if entity_type == "track" and isinstance(payload, dict):
            # Track filenames may carry ordering prefixes such as
            # ``1.01. Title``. They are structural metadata, not part of the
            # title, and older cached documents may still contain them.
            payload = dict(payload)
            if "title" in payload:
                payload["title"] = clean_music_title(payload.get("title"))
            tracks = payload.get("tracks")
            if isinstance(tracks, list):
                payload["tracks"] = [
                    {
                        **track,
                        "title": clean_music_title(track.get("title")),
                    }
                    if isinstance(track, dict) and "title" in track
                    else track
                    for track in tracks
                ]
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "catalog_search" not in tables:
            return
        entity_query = (
            "SELECT e.id,e.library_id,p.is_primary FROM entity_provider_ids p "
            "JOIN library_entities e ON e.id=p.entity_id WHERE p.provider=? "
            "AND p.provider_id=? AND e.entity_type=?"
        )
        entity_params: list[object] = [provider, provider_id, entity_type]
        if target_entity_id:
            entity_query += " AND e.id=?"
            entity_params.append(target_entity_id)
        entities = self.db.execute(entity_query, entity_params)
        has_projection = "catalog_item_projection" in tables
        has_genres = "catalog_item_genres" in tables
        genre_columns = (
            {
                row[1]
                for row in self.db.execute("PRAGMA table_info(catalog_item_genres)")
            }
            if has_genres
            else set()
        )
        has_root_grams = "catalog_root_search_grams" in tables
        has_artwork_selection = "catalog_artwork_selection" in tables
        artwork_selection_has_provider = has_artwork_selection and "provider" in {
            row[1]
            for row in self.db.execute("PRAGMA table_info(catalog_artwork_selection)")
        }
        metadata_image_columns = (
            {row[1] for row in self.db.execute("PRAGMA table_info(metadata_images)")}
            if "metadata_images" in tables
            else set()
        )
        has_blur_hash = "blur_hash" in metadata_image_columns
        has_fetched_at = "fetched_at" in metadata_image_columns
        for entity_id, library_id, is_primary in entities:
            while True:
                previous_text = None
                entity = None
                payload_text = None
                title_sort = ""
                rating_sort = 0.0
                release_sort = ""
                runtime_sort = 0.0
                gram_rows = []
                genre_rows = []
                artwork_rows = []
                artwork_removals = []
                if has_projection:
                    entity_rows = self.db.execute(
                        "SELECT parent_id,entity_type FROM library_entities WHERE id=?",
                        (entity_id,),
                    )
                    entity = entity_rows[0] if entity_rows else None
                    previous = self.db.execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id=? AND locale=?",
                        (entity_id, locale),
                    )
                    previous_text = previous[0][0] if previous else None
                    try:
                        merged = json.loads(previous_text) if previous_text else {}
                    except (TypeError, ValueError, json.JSONDecodeError):
                        merged = {}
                    if not isinstance(merged, dict):
                        merged = {}
                    local_fields = {
                        str(field)
                        for field in merged.get("_localMetadataFields", [])
                        if isinstance(field, str)
                    }
                    local_fallbacks = merged.get("_localMetadataFallbacks")
                    if not isinstance(local_fallbacks, dict):
                        local_fallbacks = {}
                    if provider == "local" and replace_metadata:
                        for field in local_fields:
                            fallback = local_fallbacks.get(field)
                            if _usable_projection_value(fallback):
                                merged[field] = fallback
                            else:
                                merged.pop(field, None)
                        local_fields = set()
                    if replace_metadata and is_primary:
                        for field in (TEXT_FIELDS | FACT_FIELDS) - {"trailers"}:
                            if field not in local_fields:
                                merged.pop(field, None)
                    for field in (TEXT_FIELDS | FACT_FIELDS) - {"trailers"}:
                        candidate = payload.get(field)
                        if not _usable_projection_value(candidate):
                            continue
                        if provider != "local" and field in local_fields:
                            local_fallbacks[field] = copy.deepcopy(candidate)
                            continue
                        if (
                            provider == "local"
                            or is_primary
                            or not _usable_projection_value(merged.get(field))
                        ):
                            if provider == "local" and field not in local_fields:
                                existing = merged.get(field)
                                if _usable_projection_value(existing):
                                    local_fallbacks[field] = copy.deepcopy(existing)
                                local_fields.add(field)
                            merged[field] = copy.deepcopy(candidate)
                    if provider == "local":
                        merged["_localMetadataFields"] = sorted(local_fields)
                        merged["_localMetadataFallbacks"] = local_fallbacks
                    merged["_catalogItemProjectionSchema"] = (
                        CATALOG_ITEM_PROJECTION_SCHEMA
                    )
                    provider_ids = [
                        {"provider": row[0], "id": row[1]}
                        for row in self.db.execute(
                            "SELECT provider,provider_id FROM entity_provider_ids WHERE entity_id=?",
                            (entity_id,),
                        )
                    ]
                    trailer_reader = MetadataReadService(self.db)
                    cached_payloads = (
                        dict(trailer_reader.payloads(entity_type, provider_ids))
                        if "metadata_cache" in tables
                        else {}
                    )
                    trailer_payloads = dict(cached_payloads)
                    trailer_payloads[(provider, locale)] = payload
                    factual_payloads = dict(cached_payloads)
                    factual_payloads.setdefault((provider, locale), payload)
                    if entity_type in MUSIC_ENTITY_TYPES:
                        resolved_music = (
                            trailer_reader.resolve_raw(
                                entity_type,
                                provider_ids,
                                locale,
                                entity_id=entity_id,
                            )
                            if "metadata_cache" in tables
                            else {}
                        )
                        merged, _ = merge_music_projection_fallback(
                            merged, resolved_music
                        )
                        if resolved_music.get("tags"):
                            merged["tags"] = resolved_music["tags"]
                        if resolved_music.get("providers"):
                            merged["providers"] = resolved_music["providers"]
                        current_namespaces = payload.get("providers")
                        if (
                            provider == "lastfm"
                            and isinstance(current_namespaces, dict)
                            and isinstance(current_namespaces.get("lastfm"), dict)
                        ):
                            merged.setdefault("providers", {})["lastfm"] = (
                                copy.deepcopy(current_namespaces["lastfm"])
                            )
                        if provider == "musicbrainz" and entity_type == "artist":
                            namespace = (
                                current_namespaces.get("musicbrainz")
                                if isinstance(current_namespaces, dict)
                                else None
                            )
                            if isinstance(namespace, dict) and "utaitedb" in namespace:
                                merged.setdefault("providers", {})["musicbrainz"] = (
                                    copy.deepcopy(namespace)
                                )
                            # A disabled or unavailable enrichment cannot erase a previous match.
                    if "metadata_cache" in tables:
                        resolved_facts = trailer_reader.resolve_facts(
                            entity_type,
                            provider_ids,
                            locale,
                            payloads=factual_payloads,
                        )
                        for field in FACT_FIELDS - {"trailers"}:
                            if field in local_fields:
                                continue
                            merged.pop(field, None)
                            candidate = resolved_facts.get(field)
                            if _usable_projection_value(candidate):
                                merged[field] = copy.deepcopy(candidate)
                    if entity_type == "track":
                        self._apply_music_track_context(
                            entity_id, locale, merged, local_fields
                        )
                    trailer_original = next(
                        (
                            _canonical_metadata_language(value.get("originalLanguage"))
                            for value in trailer_payloads.values()
                            if value.get("originalLanguage")
                        ),
                        None,
                    )
                    merged["trailers"] = MetadataReadService._localized_trailers(
                        trailer_payloads,
                        trailer_reader.providers(entity_type),
                        locale,
                        trailer_original,
                    )
                    current_images = merged.get("images")
                    if not isinstance(current_images, dict):
                        current_images = {}
                    artwork_providers = merged.get("_catalogArtworkProviders")
                    if not isinstance(artwork_providers, dict):
                        artwork_providers = {}
                    # Projections written before the provider provenance field
                    # was introduced can still have valid images but no owner.
                    # Seed missing ownership from the indexed selection rows so
                    # a refresh by a secondary provider can replace its own
                    # categories without disturbing primary-owned artwork.
                    if artwork_selection_has_provider:
                        selected_rows = self.db.execute(
                            "SELECT image_type,provider,local_path FROM catalog_artwork_selection "
                            "WHERE entity_id=? AND locale=? AND provider<>''",
                            (entity_id, locale),
                        )
                        selected_types: set[str] = set()
                        for (
                            selected_type,
                            selected_provider,
                            selected_path,
                        ) in selected_rows:
                            if _ready_file(selected_path):
                                selected_types.add(selected_type)
                                artwork_providers.setdefault(
                                    selected_type, selected_provider
                                )
                            elif (
                                artwork_providers.get(selected_type)
                                == selected_provider
                            ):
                                current_images.pop(selected_type, None)
                                artwork_providers.pop(selected_type, None)
                        for owned_type in [
                            image_type
                            for image_type, owner in artwork_providers.items()
                            if owner == provider and image_type not in selected_types
                        ]:
                            current_images.pop(owned_type, None)
                            artwork_providers.pop(owned_type, None)
                    artwork_fallbacks = merged.get("_catalogArtworkFallbacks")
                    if not isinstance(artwork_fallbacks, dict):
                        artwork_fallbacks = {}
                    for local_type in [
                        image_type
                        for image_type, owner in artwork_providers.items()
                        if owner == "local"
                    ]:
                        fallback = artwork_fallbacks.pop(local_type, None)
                        if (
                            isinstance(fallback, dict)
                            and isinstance(fallback.get("image"), dict)
                            and fallback.get("provider")
                        ):
                            current_images[local_type] = fallback["image"]
                            artwork_providers[local_type] = fallback["provider"]
                        else:
                            current_images.pop(local_type, None)
                            artwork_providers.pop(local_type, None)
                    global_artwork = self._global_ready_artwork(
                        entity_id,
                        entity_type,
                        locale,
                        payload,
                        provider_ids,
                        provider,
                    )
                    for image_type, (
                        choice,
                        cached_row,
                        selected_provider,
                    ) in global_artwork.items():
                        if preserve_artwork and image_type in preserve_artwork:
                            continue
                        projected = {
                            "url": f"/api/catalog/items/{entity_id}/images/{image_type}?language={locale}",
                            "language": choice.get("language"),
                            "width": choice.get("width") or 0,
                            "height": choice.get("height") or 0,
                        }
                        version = _asset_version(
                            cached_row[0],
                            f"{choice.get('url') or ''}:{cached_row[2] or ''}",
                        )
                        projected["url"] += f"&v={version}"
                        if image_type != "Logo" and cached_row[1]:
                            projected["blurHash"] = cached_row[1]
                        if has_artwork_selection:
                            artwork_rows.append(
                                (
                                    entity_id,
                                    locale,
                                    image_type,
                                    selected_provider,
                                    cached_row[0],
                                    cached_row[1],
                                    version,
                                )
                            )
                        current_images[image_type] = projected
                        artwork_providers[image_type] = selected_provider
                    if "media_files" in tables:
                        media_columns = {
                            row[1]
                            for row in self.db.execute("PRAGMA table_info(media_files)")
                        }
                        if "quick_fingerprint" in media_columns:
                            blur_field = (
                                ",image_blur_hash"
                                if "image_blur_hash" in media_columns
                                else ",NULL"
                            )
                            selected_local: set[str] = set()
                            for (
                                relative_path,
                                fingerprint,
                                blur_hash,
                            ) in self.db.execute(
                                "SELECT relative_path,quick_fingerprint"
                                + blur_field
                                + " FROM media_files WHERE entity_id=? AND role='image' ORDER BY relative_path COLLATE NOCASE",
                                (entity_id,),
                            ):
                                stem = Path(relative_path or "").stem.casefold()
                                for image_type, names in LOCAL_ARTWORK_NAMES.items():
                                    if (
                                        image_type in selected_local
                                        or local_artwork_type(stem) != image_type
                                        or not fingerprint
                                    ):
                                        continue
                                    if image_type in current_images:
                                        artwork_fallbacks[image_type] = {
                                            "image": current_images[image_type],
                                            "provider": artwork_providers.get(
                                                image_type
                                            ),
                                        }
                                    local_image = {
                                        "url": f"/api/catalog/items/{entity_id}/images/{image_type}?language={locale}&v={str(fingerprint)[:12]}",
                                        "language": None,
                                        "width": 0,
                                        "height": 0,
                                    }
                                    if image_type != "Logo" and blur_hash:
                                        local_image["blurHash"] = blur_hash
                                    current_images[image_type] = local_image
                                    artwork_providers[image_type] = "local"
                                    selected_local.add(image_type)
                                    break
                    merged["images"] = current_images
                    merged["_catalogArtworkProviders"] = artwork_providers
                    merged["_catalogArtworkFallbacks"] = artwork_fallbacks
                    payload_text = json.dumps(merged, ensure_ascii=False)
                    title_sort = normalize_search_text(merged.get("title") or "")
                    rating_sort = float(merged.get("communityRating") or 0)
                    release_sort = str(
                        merged.get("date") or merged.get("releaseDate") or ""
                    )
                    runtime_sort = float(merged.get("runtimeMinutes") or 0)
                    if entity and (
                        entity[1] in {"artist", "release", "track"}
                        or (
                            entity[0] is None
                            and entity[1] in {"movie", "series", "collection"}
                        )
                    ):
                        documents = [(locale, merged.get("title") or "")]
                        if merged.get("originalTitle"):
                            documents.append(("original", merged["originalTitle"]))
                        gram_rows = [
                            (
                                gram,
                                entity_id,
                                document_locale,
                                library_id,
                                normalize_search_text(document_title),
                            )
                            for document_locale, document_title in documents
                            for gram in search_grams(document_title)
                        ]
                    genres = merged.get("genres") or merged.get("tags") or []
                    genre_rows = [
                        (
                            entity_id,
                            locale,
                            library_id,
                            entity[1] if entity else entity_type,
                            normalize_search_text(genre),
                            str(genre).strip(),
                        )
                        for genre in genres
                        if isinstance(genre, str) and genre.strip()
                    ]
                with self.db.transaction() as cursor:
                    if has_projection:
                        current = cursor.execute(
                            "SELECT payload FROM catalog_item_projection WHERE entity_id=? AND locale=?",
                            (entity_id, locale),
                        ).fetchone()
                        current_text = current[0] if current else None
                        if current_text != previous_text:
                            continue
                        if current_text == payload_text:
                            # The provider result produced the same complete
                            # projection. Avoid rewriting search grams,
                            # genres, and artwork selections on every scan.
                            break
                    self._delete_legacy_search_rows(cursor, tables, entity_id, locale)
                    if merged.get("title"):
                        self._insert_legacy_search_row(
                            cursor,
                            tables,
                            entity_id,
                            library_id,
                            locale,
                            str(merged["title"]),
                        )
                    if merged.get("originalTitle"):
                        self._delete_legacy_search_rows(
                            cursor, tables, entity_id, "original"
                        )
                        self._insert_legacy_search_row(
                            cursor,
                            tables,
                            entity_id,
                            library_id,
                            "original",
                            str(merged["originalTitle"]),
                        )
                    if has_projection:
                        cursor.execute(
                            "INSERT INTO catalog_item_projection(entity_id,locale,library_id,parent_id,entity_type,payload,title_sort,rating_sort,release_sort,runtime_sort,updated_at,generation) VALUES(?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP,1) "
                            "ON CONFLICT(entity_id,locale) DO UPDATE SET library_id=excluded.library_id,parent_id=excluded.parent_id,entity_type=excluded.entity_type,payload=excluded.payload,title_sort=excluded.title_sort,rating_sort=excluded.rating_sort,release_sort=excluded.release_sort,runtime_sort=excluded.runtime_sort,updated_at=excluded.updated_at",
                            (
                                entity_id,
                                locale,
                                library_id,
                                entity[0] if entity else None,
                                entity[1] if entity else entity_type,
                                payload_text,
                                title_sort,
                                rating_sort,
                                release_sort,
                                runtime_sort,
                            ),
                        )
                        cursor.execute(
                            "DELETE FROM catalog_search_grams WHERE entity_id=? AND locale=?",
                            (entity_id, locale),
                        )
                        cursor.execute(
                            "DELETE FROM catalog_search_grams WHERE entity_id=? AND locale='original'",
                            (entity_id,),
                        )
                        cursor.executemany(
                            "INSERT OR IGNORE INTO catalog_search_grams(gram,entity_id,locale,library_id,parent_id) VALUES(?,?,?,?,NULL)",
                            [row[:4] for row in gram_rows],
                        )
                        if has_root_grams:
                            cursor.execute(
                                "DELETE FROM catalog_root_search_grams WHERE entity_id=? AND locale=?",
                                (entity_id, locale),
                            )
                            cursor.execute(
                                "DELETE FROM catalog_root_search_grams WHERE entity_id=? AND locale='original'",
                                (entity_id,),
                            )
                            cursor.executemany(
                                "INSERT OR IGNORE INTO catalog_root_search_grams(gram,entity_id,locale,library_id,title_sort) VALUES(?,?,?,?,?)",
                                gram_rows,
                            )
                        if has_genres:
                            cursor.execute(
                                "DELETE FROM catalog_item_genres WHERE entity_id=? AND locale=?",
                                (entity_id, locale),
                            )
                            if {"library_id", "entity_type"} <= genre_columns:
                                cursor.executemany(
                                    "INSERT OR IGNORE INTO catalog_item_genres(entity_id,locale,library_id,entity_type,genre_key,genre_name) VALUES(?,?,?,?,?,?)",
                                    genre_rows,
                                )
                            else:
                                cursor.executemany(
                                    "INSERT OR IGNORE INTO catalog_item_genres(entity_id,locale,genre_key,genre_name) VALUES(?,?,?,?)",
                                    [
                                        (row[0], row[1], row[4], row[5])
                                        for row in genre_rows
                                    ],
                                )
                        if has_artwork_selection:
                            if artwork_removals:
                                cursor.executemany(
                                    "DELETE FROM catalog_artwork_selection WHERE entity_id=? AND locale=? AND provider=? AND image_type=?",
                                    [
                                        (entity_id, locale, provider, image_type)
                                        for image_type in set(artwork_removals)
                                    ],
                                )
                            cursor.executemany(
                                "INSERT INTO catalog_artwork_selection(entity_id,locale,image_type,provider,local_path,blur_hash,version,updated_at) VALUES(?,?,?,?,?,?,?,CURRENT_TIMESTAMP) "
                                "ON CONFLICT(entity_id,locale,image_type) DO UPDATE SET provider=excluded.provider,local_path=excluded.local_path,blur_hash=excluded.blur_hash,version=excluded.version,updated_at=excluded.updated_at",
                                artwork_rows,
                            )
                break


def reproject_entity_artwork(
    db, entity_id: str, locales: Iterable[str] | None = None
) -> int:
    return MetadataSearchProjection(db).reproject_entity_artwork(entity_id, locales)


def repair_music_track_contexts(
    db,
    library_id: str,
    should_terminate=None,
    release_ids: Iterable[str] | None = None,
) -> int:
    """Repair stale track album fields without contacting a provider.

    This is deliberately cache/read-model only. It can correct catalogs that
    were built before release-contextual projections existed, even when the
    provider is unavailable and no source file changed.
    """
    should_terminate = should_terminate or (lambda: False)
    tables = {
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if not {"library_entities", "catalog_item_projection"}.issubset(tables):
        return 0
    locales = list(MetadataLanguageSettings().get()) or ["en"]
    projection = MetadataSearchProjection(db)
    scoped_releases = (
        {str(value) for value in release_ids if value}
        if release_ids is not None
        else None
    )
    if scoped_releases is not None and not scoped_releases:
        return 0
    if scoped_releases is None:
        rows = db.execute(
            "SELECT id FROM library_entities WHERE library_id=? AND entity_type='track' "
            "ORDER BY relative_path COLLATE NOCASE,id",
            (library_id,),
        )
    else:
        placeholders = ",".join("?" for _ in scoped_releases)
        rows = db.execute(
            "SELECT track.id FROM library_entities track "
            "JOIN library_entities release ON release.id=track.parent_id "
            "WHERE track.library_id=? AND track.entity_type='track' "
            f"AND release.id IN ({placeholders}) "
            "ORDER BY track.relative_path COLLATE NOCASE,track.id",
            (library_id, *sorted(scoped_releases)),
        )
    track_ids = [str(entity_id) for (entity_id,) in rows]
    corrected = 0
    for locale in locales:
        if should_terminate():
            return corrected
        payloads: dict[str, str] = {}
        for offset in range(0, len(track_ids), 500):
            chunk = track_ids[offset : offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            payloads.update(
                {
                    str(entity_id): payload
                    for entity_id, payload in db.execute(
                        "SELECT entity_id,payload FROM catalog_item_projection "
                        f"WHERE entity_id IN ({placeholders}) AND locale=?",
                        [*chunk, locale],
                    )
                }
            )
        contexts = projection._music_track_context_batch(track_ids, locale)
        updates = []
        for entity_id in track_ids:
            if should_terminate():
                return corrected
            encoded = payloads.get(entity_id)
            expected = contexts.get(entity_id)
            if encoded is None or not expected:
                continue
            try:
                payload = json.loads(encoded or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            local_fields = {
                field
                for field in payload.get("_localMetadataFields", [])
                if isinstance(field, str)
            }
            before = (payload.get("albumId"), payload.get("album"))
            if expected.get("albumId"):
                payload["albumId"] = expected["albumId"]
            else:
                payload.pop("albumId", None)
            if "album" not in local_fields:
                if expected.get("album"):
                    payload["album"] = expected["album"]
                else:
                    payload.pop("album", None)
            after = (payload.get("albumId"), payload.get("album"))
            if before == after:
                continue
            updates.append(
                (
                    "UPDATE catalog_item_projection SET payload=?,updated_at=CURRENT_TIMESTAMP "
                    "WHERE entity_id=? AND locale=?",
                    (json.dumps(payload, ensure_ascii=False), entity_id, locale),
                )
            )
        if updates:
            write_many = getattr(db, "write_many", None)
            if callable(write_many):
                write_many(updates)
            else:
                for query, params in updates:
                    db.execute(query, params)
            corrected += len(updates)
    return corrected


class MetadataReadService:
    """Resolve metadata consistently for public and administrator callers."""

    def __init__(self, db=None, cache: MetadataCache | None = None):
        if db is None:
            from app.config import Config

            db = Config().database
        self.db = db
        self.cache = cache or MetadataCache()
        self._metadata_image_columns: set[str] | None = None
        self._blur_hashes: dict[tuple[str, str, str, str, str], str | None] = {}
        self._payloads: dict[
            tuple[str, tuple[tuple[str, str], ...]], dict[tuple[str, str], dict]
        ] = {}
        self._public_resolutions: dict[
            tuple[str, str, tuple[tuple[str, str], ...], str, bool], dict
        ] = {}

    @staticmethod
    def providers(entity_type: str) -> list[str]:
        return list(PROVIDER_PRIORITIES.get(entity_type, []))

    def payloads(
        self, entity_type: str, provider_ids: Iterable[dict]
    ) -> dict[tuple[str, str], dict]:
        provider_ids = list(provider_ids)
        identities = tuple(
            sorted(
                (str(identity.get("provider")), str(identity.get("id")))
                for identity in provider_ids
                if identity.get("provider") and identity.get("id")
            )
        )
        cache_key = (entity_type, identities)
        cached = self._payloads.get(cache_key)
        if cached is not None:
            return cached
        payloads: dict[tuple[str, str], dict] = {}
        for identity in provider_ids:
            provider = identity.get("provider")
            provider_id = identity.get("id")
            if not provider or not provider_id:
                continue
            rows = self.db.execute(
                "SELECT locale,payload FROM metadata_cache WHERE provider=? AND entity_type=? AND provider_id=?",
                (provider, entity_type, provider_id),
            )
            for locale, encoded in rows:
                try:
                    value = json.loads(encoded)
                except (TypeError, json.JSONDecodeError):
                    continue
                if (
                    isinstance(value, dict)
                    and value.get("_imageLanguageSchema") == IMAGE_LANGUAGE_SCHEMA
                ):
                    if provider == "lastfm":
                        value = _sanitize_lastfm_payload(value)
                    payloads.setdefault((provider, locale), value)
        self._payloads[cache_key] = payloads
        return payloads

    def _resolution_context(
        self,
        entity_type: str,
        provider_ids: list[dict],
        payloads: dict[tuple[str, str], dict],
        requested: str,
    ) -> tuple[list[str], list[str], set[str], str | None]:
        available = {locale for _, locale in payloads}
        original = next(
            (
                _canonical_metadata_language(value.get("originalLanguage"))
                for value in payloads.values()
                if value.get("originalLanguage")
            ),
            None,
        )
        configured = MetadataLanguageSettings().get()
        tiers = fallback_tiers(
            requested,
            original,
            media=False,
            include_english=any(language_family(value) == "en" for value in configured),
        )
        has_local_identity = any(
            identity.get("provider") == "local" for identity in provider_ids
        )
        has_music_neutral_identity = (
            entity_type in MUSICBRAINZ_NEUTRAL_ENTITY_TYPES
            and any(
                identity.get("provider") in {"musicbrainz", "local"}
                for identity in provider_ids
            )
        )
        if has_music_neutral_identity or has_local_identity:
            # MusicBrainz audio metadata is locale-neutral. Keep the catalog
            # language selection API intact, but allow the neutral cache bucket
            # to satisfy every configured display locale before the generic
            # English/original-language fallbacks.
            tiers = list(dict.fromkeys([requested, "", *tiers[1:]]))
        return self.providers(entity_type), tiers, available, original

    @staticmethod
    def _resolve_fact_fields(
        payloads: dict[tuple[str, str], dict],
        providers: list[str],
        tiers: list[str],
        available: set[str],
        fields: Iterable[str] | None = None,
    ) -> dict:
        if fields is None:
            fields = FACT_FIELDS
        result: dict = {}
        for key in fields:
            for provider in providers:
                value = next(
                    (
                        payloads[(provider, locale)].get(key)
                        for tier in tiers
                        for locale in locale_variants(tier, available)
                        if (provider, locale) in payloads
                        and usable_text(key, payloads[(provider, locale)].get(key))
                    ),
                    None,
                )
                if nonempty(value):
                    result[key] = (
                        _canonical_metadata_language(value)
                        if key == "originalLanguage"
                        else value
                    )
                    break
        return result

    def resolve_facts(
        self,
        entity_type: str,
        provider_ids: Iterable[dict],
        requested: str,
        *,
        payloads: dict[tuple[str, str], dict] | None = None,
    ) -> dict:
        provider_ids = list(provider_ids)
        payloads = (
            payloads
            if payloads is not None
            else self.payloads(entity_type, provider_ids)
        )
        providers, tiers, available, _original = self._resolution_context(
            entity_type, provider_ids, payloads, requested
        )
        return self._resolve_fact_fields(
            payloads,
            providers,
            tiers,
            available,
            fields=FACT_FIELDS - {"trailers"},
        )

    def resolve_raw(
        self,
        entity_type: str,
        provider_ids: Iterable[dict],
        requested: str,
        *,
        entity_id: str | None = None,
    ) -> dict:
        provider_ids = list(provider_ids)
        payloads = self.payloads(entity_type, provider_ids)
        providers, tiers, available, original = self._resolution_context(
            entity_type, provider_ids, payloads, requested
        )
        result: dict = {}

        for key in TEXT_FIELDS:
            # MusicBrainz release/recording credits are locale-neutral. For
            # credit fields, provider precedence must be evaluated before
            # locale preference; otherwise a localized Last.fm fallback can
            # replace the richer neutral MusicBrainz credit list.
            provider_first = (
                entity_type in MUSIC_ENTITY_TYPES and key in MUSIC_CREDIT_FIELDS
            )
            if provider_first:
                for provider in providers:
                    found = False
                    for tier in tiers:
                        for locale in locale_variants(tier, available):
                            value = payloads.get((provider, locale), {}).get(key)
                            if usable_text(key, value):
                                result[key] = value
                                found = True
                                break
                        if found:
                            break
                    if found:
                        break
                continue
            for tier in tiers:
                found = False
                for locale in locale_variants(tier, available):
                    for provider in providers:
                        value = payloads.get((provider, locale), {}).get(key)
                        if usable_text(key, value):
                            result[key] = value
                            found = True
                            break
                    if found:
                        break
                if found:
                    break

        if entity_type in {"artist", "release", "track"}:
            tags = _music_tag_union(payloads, providers, tiers, available)
            if tags:
                result["tags"] = tags

        if isinstance(result.get("people"), list):
            result["people"] = [
                {
                    key: value
                    for key, value in person.items()
                    if key in {"name", "role", "department", "order"}
                }
                for person in result["people"]
                if isinstance(person, dict)
            ]

        result.update(self._resolve_fact_fields(payloads, providers, tiers, available))

        locale_order: list[str] = []
        for tier in tiers:
            for locale in locale_variants(tier, available):
                if locale not in locale_order:
                    locale_order.append(locale)
        locale_order.extend(
            sorted(locale for locale in available if locale not in locale_order)
        )
        images = []
        for provider in providers:
            for locale in locale_order:
                payload = payloads.get((provider, locale))
                if not payload:
                    continue
                images.extend(
                    image
                    for image in payload.get("images", []) or []
                    if isinstance(image, dict)
                    and image.get("type") in ARTWORK_CATEGORY_SET
                )
        result["images"] = images
        provider_values = {}
        for provider in providers:
            for tier in tiers:
                found = False
                for locale in locale_variants(tier, available):
                    value = payloads.get((provider, locale), {}).get("providers")
                    namespace = value.get(provider) if isinstance(value, dict) else None
                    if isinstance(namespace, dict) and namespace:
                        provider_values[provider] = copy.deepcopy(namespace)
                        found = True
                        break
                if found:
                    break
        if provider_values:
            result["providers"] = provider_values
        result["trailers"] = self._localized_trailers(
            payloads, providers, requested, original
        )
        if entity_type == "track" and entity_id:
            context = MetadataSearchProjection(self.db)._music_track_context(
                entity_id, requested
            )
            if context:
                if context.get("albumId"):
                    result["albumId"] = context["albumId"]
                else:
                    result.pop("albumId", None)
                local_album = next(
                    (
                        value.get("album")
                        for (provider, _locale), value in payloads.items()
                        if provider == "local"
                        and isinstance(value, dict)
                        and usable_text("album", value.get("album"))
                    ),
                    None,
                )
                if local_album:
                    result["album"] = local_album
                elif context.get("album"):
                    result["album"] = context["album"]
                else:
                    result.pop("album", None)
        return result

    def resolve_public(
        self,
        entity_id: str,
        entity_type: str,
        provider_ids: Iterable[dict],
        requested: str,
    ) -> dict:
        provider_ids = list(provider_ids)
        identities = tuple(
            sorted(
                (str(identity.get("provider")), str(identity.get("id")))
                for identity in provider_ids
                if identity.get("provider") and identity.get("id")
            )
        )
        prefer_no_language_for_backdrop = (
            MetadataLanguageSettings().prefer_no_language_for_backdrop()
        )
        cache_key = (
            entity_id,
            entity_type,
            identities,
            requested,
            prefer_no_language_for_backdrop,
        )
        cached = self._public_resolutions.get(cache_key)
        if cached is not None:
            cached_images = (cached.get("metadata") or {}).get("images")
            if isinstance(cached_images, dict) and any(
                isinstance(image, dict) and image.get("url")
                for image in cached_images.values()
            ):
                return copy.deepcopy(cached)
            # Artwork may have been selected before the scan's image asset
            # finished publishing. Do not keep that empty result in the
            # process cache once a later catalog read can see the ready file.
            self._public_resolutions.pop(cache_key, None)
        raw = self.resolve_raw(
            entity_type, provider_ids, requested, entity_id=entity_id
        )
        original = raw.get("originalLanguage")
        providers = self.providers(entity_type)
        selected = {}
        for image_type in sorted(ARTWORK_CATEGORY_SET):
            choice = self.ready_artwork(
                entity_type,
                provider_ids,
                raw.get("images", []),
                requested,
                image_type,
                original,
                providers,
                entity_id=entity_id,
                prefer_no_language_for_backdrop=prefer_no_language_for_backdrop,
            )
            if choice:
                image = {
                    "url": f"/api/catalog/items/{entity_id}/images/{image_type}?language={requested}",
                    "language": choice.get("language"),
                    "width": choice.get("width") or 0,
                    "height": choice.get("height") or 0,
                }
                blur_hash = (
                    choice.get("blurHash")
                    if choice.get("provider") == "screen_extractor"
                    else self._image_blur_hash(
                        choice.get("provider"),
                        entity_type,
                        next(
                            (
                                identity.get("id")
                                for identity in provider_ids
                                if identity.get("provider") == choice.get("provider")
                            ),
                            None,
                        ),
                        image_type,
                        choice.get("url"),
                    )
                )
                if blur_hash and image_type != "Logo":
                    image["blurHash"] = blur_hash
                selected[image_type] = image
        raw["images"] = selected
        resolved = {
            "itemId": entity_id,
            "requestedLanguage": requested,
            "originalLanguage": original,
            "metadata": raw,
        }
        self._public_resolutions[cache_key] = copy.deepcopy(resolved)
        return resolved

    def _cached_music_documents(
        self, entity_type: str, provider_ids: Iterable[dict]
    ) -> list[tuple[str, str, dict[str, dict]]]:
        """Snapshot cached music documents for a bounded background repair."""
        if entity_type not in MUSIC_ENTITY_TYPES:
            return []
        if not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata_cache'"
        ):
            return []
        documents: list[tuple[str, str, dict[str, dict]]] = []
        for identity in provider_ids:
            provider = str(identity.get("provider") or "")
            provider_id = str(identity.get("id") or "")
            if not provider or not provider_id:
                continue
            rows = self.db.execute(
                "SELECT locale,payload FROM metadata_cache "
                "WHERE provider=? AND entity_type=? AND provider_id=?",
                (provider, entity_type, provider_id),
            )
            localized: dict[str, dict] = {}
            for locale, encoded in rows:
                try:
                    value = json.loads(encoded)
                except (TypeError, json.JSONDecodeError):
                    continue
                if (
                    not isinstance(value, dict)
                    or value.get("_imageLanguageSchema") != IMAGE_LANGUAGE_SCHEMA
                ):
                    continue
                if provider == "lastfm":
                    value = _sanitize_lastfm_payload(value)
                localized[str(locale)] = value
            if localized:
                documents.append((provider, provider_id, localized))
        return documents

    @staticmethod
    def _documents_have_artwork(
        documents: Iterable[tuple[str, str, dict[str, dict]]],
    ) -> bool:
        return any(
            isinstance(document.get("images"), list)
            and any(
                isinstance(image, dict)
                and image.get("type") in ARTWORK_CATEGORY_SET
                and isinstance(image.get("url"), str)
                and image.get("url")
                for image in document.get("images", [])
            )
            for _provider, _provider_id, localized in documents
            for document in localized.values()
        )

    def schedule_music_cache_repair(
        self,
        entity_id: str,
        entity_type: str,
        provider_ids: Iterable[dict],
        *,
        projection_changed: bool,
        projection_has_artwork: bool,
    ) -> str | None:
        """Repair cached music projections/assets without provider fetching."""
        if entity_type not in MUSIC_ENTITY_TYPES:
            return None
        documents = self._cached_music_documents(entity_type, provider_ids)
        if not documents:
            return None
        has_cached_artwork = self._documents_have_artwork(documents)
        if not projection_changed and (
            projection_has_artwork or not has_cached_artwork
        ):
            return None
        snapshot = tuple(
            (provider, provider_id, localized)
            for provider, provider_id, localized in documents
        )
        digest = hashlib.sha256(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        identities = tuple(
            sorted((provider, provider_id) for provider, provider_id, _ in snapshot)
        )
        key = ("music-cache-repair", str(entity_id), entity_type, identities, digest)
        cache = self.cache

        def repair() -> None:
            self._repair_cached_music(cache, entity_id, entity_type, snapshot)

        try:
            return asset_executor.submit_once(key, repair)
        except RuntimeError:
            # Shutdown may race with a final catalog read. The read response
            # is still valid; the next process can perform the repair.
            logger.debug(
                "music cache repair could not be queued entity_id=%s entity_type=%s",
                entity_id,
                entity_type,
            )
            return None

    @staticmethod
    def _repair_cached_music(
        cache,
        entity_id: str,
        entity_type: str,
        documents: tuple[tuple[str, str, dict[str, dict]], ...],
    ) -> None:
        """Replay cached music documents and materialize their artwork."""
        writable_db = cache.db
        tables = {
            row[0]
            for row in writable_db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        configured = list(MetadataLanguageSettings().get())
        projection = MetadataSearchProjection(writable_db)
        image_ingest = (
            MetadataImageIngestService(cache) if "metadata_images" in tables else None
        )
        errors: list[Exception] = []
        for provider, provider_id, localized in documents:
            try:
                neutral = (
                    provider == "musicbrainz"
                    and entity_type in MUSICBRAINZ_NEUTRAL_ENTITY_TYPES
                ) or (provider == "local" and entity_type == "artist")
                if neutral:
                    document = localized.get("") or next(iter(localized.values()), None)
                    if not isinstance(document, dict):
                        continue
                    for locale in configured:
                        projection.project(
                            provider,
                            entity_type,
                            provider_id,
                            locale,
                            document,
                            target_entity_id=entity_id,
                        )
                    asset_documents = {"": document}
                else:
                    asset_documents = {
                        locale: document
                        for locale, document in localized.items()
                        if locale in configured
                    }
                    for locale, document in asset_documents.items():
                        projection.project(
                            provider,
                            entity_type,
                            provider_id,
                            locale,
                            document,
                            target_entity_id=entity_id,
                        )
                if image_ingest is not None and asset_documents:
                    image_kwargs = {"force": False, "complete_batch": False}
                    if entity_id:
                        image_kwargs["target_entity_id"] = entity_id
                    image_ingest.ingest_documents(
                        provider,
                        entity_type,
                        provider_id,
                        asset_documents,
                        **image_kwargs,
                    )
            except Exception as error:
                errors.append(error)
                logger.warning(
                    "cached music metadata repair failed entity_id=%s provider=%s entity_type=%s provider_id=%s error=%s",
                    entity_id,
                    provider,
                    entity_type,
                    provider_id,
                    error,
                )
        try:
            projection.reproject_entity_artwork(entity_id, configured)
        except Exception as error:
            errors.append(error)
            logger.warning(
                "cached music artwork reproject failed entity_id=%s entity_type=%s error=%s",
                entity_id,
                entity_type,
                error,
            )
        if errors:
            raise errors[0]

    def ready_artwork(
        self,
        entity_type: str,
        provider_ids: Iterable[dict],
        images: Iterable[dict],
        requested: str,
        image_type: str,
        original: str | None,
        providers: list[str] | None = None,
        entity_id: str | None = None,
        prefer_no_language_for_backdrop: bool | None = None,
    ) -> dict | None:
        """Select the first provider-ordered candidate with a ready file."""
        if prefer_no_language_for_backdrop is None:
            prefer_no_language_for_backdrop = (
                MetadataLanguageSettings().prefer_no_language_for_backdrop()
            )
        identities = {
            str(identity.get("provider")): str(identity.get("id"))
            for identity in provider_ids
            if identity.get("provider") and identity.get("id")
        }
        provider_order = providers or self.providers(entity_type)
        columns = self._metadata_image_columns
        if columns is None:
            columns = self._metadata_image_columns = {
                row[1] for row in self.db.execute("PRAGMA table_info(metadata_images)")
            }
        has_metadata_images = "metadata_images" in {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for candidate in rank_artwork_candidates(
            images,
            requested,
            image_type,
            original,
            provider_order,
            include_english=any(
                language_family(value) == "en"
                for value in MetadataLanguageSettings().get()
            ),
            prefer_no_language_for_backdrop=prefer_no_language_for_backdrop,
        ):
            provider = str(candidate.get("provider") or "")
            provider_id = identities.get(provider)
            url = candidate.get("url")
            if not provider_id or not isinstance(url, str):
                continue
            path_sql = ",local_path" if "local_path" in columns else ""
            if not has_metadata_images:
                break
            rows = self.db.execute(
                "SELECT 1" + path_sql + " FROM metadata_images WHERE provider=? "
                "AND entity_type=? AND provider_id=? AND image_type=? "
                "AND image_url=? "
                + ("AND local_path IS NOT NULL " if "local_path" in columns else "")
                + "LIMIT 1",
                (provider, entity_type, provider_id, image_type, url),
            )
            if rows and ("local_path" not in columns or _ready_file(rows[0][1])):
                return candidate
        if (
            entity_id
            and image_type == "Primary"
            and entity_type in {"movie", "episode"}
        ):
            has_screen_assets = bool(
                self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='screen_extractor_assets'"
                )
            )
            if has_screen_assets:
                from app.screen_extractor import ready_artwork

                generated = ready_artwork(self.db, entity_id, entity_type)
                if generated:
                    return generated
        return None

    def _image_blur_hash(
        self,
        provider: object,
        entity_type: str,
        provider_id: object,
        image_type: str,
        image_url: object,
    ) -> str | None:
        if self._metadata_image_columns is None:
            self._metadata_image_columns = {
                row[1] for row in self.db.execute("PRAGMA table_info(metadata_images)")
            }
        columns = self._metadata_image_columns
        if "blur_hash" not in columns or not all(
            isinstance(value, str) and value
            for value in (provider, provider_id, image_url)
        ):
            return None
        key = (provider, entity_type, provider_id, image_type, image_url)
        if key in self._blur_hashes:
            return self._blur_hashes[key]
        rows = self.db.execute(
            "SELECT blur_hash FROM metadata_images WHERE provider=? AND entity_type=? AND provider_id=? AND image_type=? AND image_url=? AND blur_hash IS NOT NULL LIMIT 1",
            (provider, entity_type, provider_id, image_type, image_url),
        )
        value = rows[0][0] if rows and rows[0][0] else None
        self._blur_hashes[key] = value
        return value

    @staticmethod
    def _localized_trailers(
        payloads: dict[tuple[str, str], dict],
        providers: list[str],
        requested: str,
        original: str | None,
    ) -> list[dict]:
        configured = MetadataLanguageSettings().get()
        tiers = fallback_tiers(
            requested,
            original,
            media=True,
            include_english=any(language_family(value) == "en" for value in configured),
        )
        provider_rank = {value: index for index, value in enumerate(providers)}
        candidates = []
        for (provider, locale), payload in payloads.items():
            if provider not in provider_rank:
                continue
            for trailer in payload.get("trailers", []) or []:
                if not isinstance(trailer, dict) or not trailer.get("url"):
                    continue
                trailer_language = trailer.get("language") or ""
                rank = 99
                for index, tier in enumerate(tiers):
                    trailer_tag = str(trailer_language).lower().replace("_", "-")
                    tier_tag = str(tier).lower().replace("_", "-")
                    if trailer_tag == tier_tag:
                        rank = index * 2
                        break
                    if (
                        trailer_tag
                        and tier_tag
                        and language_family(trailer_tag) == language_family(tier_tag)
                    ):
                        rank = index * 2 + 1
                        break
                    if rank < 99:
                        break
                if rank < 99:
                    clean = {
                        key: trailer.get(key)
                        for key in (
                            "url",
                            "site",
                            "key",
                            "name",
                            "type",
                            "official",
                            "language",
                        )
                        if trailer.get(key) is not None
                    }
                    candidates.append((rank, provider_rank[provider], clean))
        if not candidates:
            return []
        best_rank = min(value[0] for value in candidates)
        result = []
        seen_urls = set()
        for _, _, trailer in sorted(
            (value for value in candidates if value[0] == best_rank),
            key=lambda value: (value[1], value[2].get("url", "")),
        ):
            url = trailer.get("url")
            if url in seen_urls:
                continue
            seen_urls.add(url)
            result.append(trailer)
        return result


class MetadataIngestService:
    """Own configured-locale enumeration for scans and refresh jobs."""

    def __init__(
        self,
        metadata_service=None,
        settings: MetadataLanguageSettings | None = None,
        image_ingest=None,
        credit_ingest=None,
        background_assets: bool = True,
    ):
        if metadata_service is None:
            from app.providers import MetadataService

            metadata_service = MetadataService()
        self.metadata_service = metadata_service
        self.settings = settings or MetadataLanguageSettings()
        self._locales = self.settings.get()
        if image_ingest is None:
            cache = getattr(metadata_service, "cache", None)
            if cache is not None and getattr(cache, "db", None) is not None:
                image_ingest = MetadataImageIngestService(cache)
        self.image_ingest = image_ingest
        self.background_assets = background_assets
        self._projection_elapsed_ms = 0.0
        self._completed_ingestion: dict[tuple, None] = {}
        self._projection_completion_lock = threading.Lock()
        if credit_ingest is None:
            cache = getattr(metadata_service, "cache", None)
            if cache is not None and getattr(cache, "db", None) is not None:
                credit_ingest = PersonCreditIngestService(cache)
        self.credit_ingest = credit_ingest

    @staticmethod
    def _document_digest(document: dict) -> str:
        return hashlib.sha256(
            json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()

    @classmethod
    def _local_release_context_digest(cls, document: dict) -> str:
        context = {
            key: document.get(key)
            for key in (
                "album",
                "albumId",
                "releaseId",
                "releaseGroupId",
                "title",
                "trackNumber",
                "discNumber",
                "position",
                "disc",
                "albumArtist",
                "artists",
                "contributingArtists",
            )
            if key in document
        }
        return cls._document_digest(context)

    def _projection_tables(self, db) -> set[str]:
        execute = getattr(db, "execute", None)
        if not callable(execute):
            return set()
        cache_key = id(db)
        cached = getattr(self, "_projection_table_cache", {}).get(cache_key)
        if cached is not None:
            return cached
        try:
            tables = {
                str(row[0])
                for row in execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        except Exception:
            return set()
        if not hasattr(self, "_projection_table_cache"):
            self._projection_table_cache = {}
        self._projection_table_cache[cache_key] = tables
        return tables

    def _projection_is_complete(
        self,
        db,
        entity_id: str,
        locale: str,
        normalized: dict,
    ) -> bool:
        """Conservatively verify the cached projection before skipping work."""
        tables = self._projection_tables(db)
        execute = getattr(db, "execute", None)
        if "catalog_item_projection" not in tables or not callable(execute):
            return False
        try:
            if not execute(
                "SELECT 1 FROM catalog_item_projection WHERE entity_id=? AND locale=? LIMIT 1",
                (entity_id, locale),
            ):
                return False
            title = normalized.get("title")
            if "catalog_search" in tables and title:
                if not execute(
                    "SELECT 1 FROM catalog_search WHERE entity_id=? AND locale=? LIMIT 1",
                    (entity_id, locale),
                ):
                    return False
            expected_genres = {
                normalize_search_text(value)
                for value in (normalized.get("genres") or normalized.get("tags") or [])
                if isinstance(value, str) and value.strip()
            }
            if expected_genres and "catalog_item_genres" in tables:
                rows = execute(
                    "SELECT COUNT(*) FROM catalog_item_genres WHERE entity_id=? AND locale=?",
                    (entity_id, locale),
                )
                if not rows or int(rows[0][0] or 0) < len(expected_genres):
                    return False
            expected_images = {
                str(value.get("type"))
                for value in normalized.get("images", []) or []
                if isinstance(value, dict) and value.get("type") and value.get("url")
            }
            if expected_images and "catalog_artwork_selection" in tables:
                rows = execute(
                    "SELECT COUNT(DISTINCT image_type) FROM catalog_artwork_selection "
                    "WHERE entity_id=? AND locale=?",
                    (entity_id, locale),
                )
                if not rows or int(rows[0][0] or 0) < len(expected_images):
                    return False
        except Exception:
            return False
        return True

    def _ingestion_key(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        normalized: dict,
        *,
        replace_metadata: bool,
        target_entity_id: str | None,
    ) -> tuple:
        return (
            provider,
            entity_type,
            str(provider_id),
            str(target_entity_id or ""),
            locale,
            self._document_digest(normalized),
            self._local_release_context_digest(normalized),
            bool(replace_metadata),
        )

    def _project(
        self,
        db,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        normalized: dict,
        *,
        replace_metadata: bool = False,
        target_entity_id: str | None = None,
    ) -> None:
        key = self._ingestion_key(
            provider,
            entity_type,
            provider_id,
            locale,
            normalized,
            replace_metadata=replace_metadata,
            target_entity_id=target_entity_id,
        )
        with self._projection_completion_lock:
            completed = key in self._completed_ingestion
        if (
            completed
            and target_entity_id
            and self._projection_is_complete(db, target_entity_id, locale, normalized)
        ):
            return
        started = time.monotonic()
        MetadataSearchProjection(db).project(
            provider,
            entity_type,
            provider_id,
            locale,
            normalized,
            replace_metadata=replace_metadata,
            target_entity_id=target_entity_id,
        )
        self._projection_elapsed_ms += max(0.0, time.monotonic() - started) * 1000.0
        with self._projection_completion_lock:
            self._completed_ingestion[key] = None
            while len(self._completed_ingestion) > 4096:
                self._completed_ingestion.pop(next(iter(self._completed_ingestion)))

    def locales(self) -> list[str]:
        return list(self._locales)

    def _reproject_music_assets(self, entity_type: str, entity_id: str | None) -> None:
        """Refresh music artwork selection after background assets complete."""
        if entity_type not in MUSIC_ENTITY_TYPES or not entity_id:
            return
        cache = getattr(self.metadata_service, "cache", None)
        db = getattr(cache, "db", None)
        if db is None:
            return
        try:
            MetadataSearchProjection(db).reproject_entity_artwork(
                entity_id, self.locales()
            )
        except Exception as error:
            logger.warning(
                "music artwork reprojection failed entity_id=%s entity_type=%s error=%s",
                entity_id,
                entity_type,
                error,
            )

    def _music_assets_are_current(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        documents: dict[str, dict],
        *,
        complete_batch: bool,
        target_entity_id: str | None,
    ) -> bool:
        """Avoid replaying a completed music artwork batch.

        Music scans frequently re-ingest the same cached provider document
        while repairing a changed entity.  The asset executor only coalesces
        work that is still pending, so a completed batch would otherwise be
        submitted again on every scan.  The image service verifies the actual
        target files, metadata rows, and catalog selections before this fast
        path is allowed to skip the batch.
        """
        if (
            provider not in {"musicbrainz", "lastfm"}
            or entity_type not in MUSIC_ENTITY_TYPES
            or not target_entity_id
            or self.image_ingest is None
        ):
            return False
        checker = getattr(self.image_ingest, "documents_are_current", None)
        if not callable(checker):
            return False
        try:
            return (
                checker(
                    provider,
                    entity_type,
                    provider_id,
                    documents,
                    complete_batch=complete_batch,
                    catalog_locales=self.locales(),
                    target_entity_id=target_entity_id,
                )
                is True
            )
        except Exception:
            # Readiness is an optimization only.  If a legacy schema or a
            # transient read prevents verification, retain the existing asset
            # submission and repair behavior.
            logger.debug(
                "music artwork readiness check deferred provider=%s entity_type=%s provider_id=%s target_entity_id=%s",
                provider,
                entity_type,
                provider_id,
                target_entity_id,
                exc_info=True,
            )
            return False

    def _submit_asset_work(
        self,
        key: tuple,
        work,
        *,
        provider: str,
        entity_type: str,
        provider_id: str,
        documents: dict[str, dict],
        force_assets: bool,
        complete_batch: bool,
        target_entity_id: str | None,
    ) -> None:
        if self.background_assets:
            if not force_assets and self._music_assets_are_current(
                provider,
                entity_type,
                provider_id,
                documents,
                complete_batch=complete_batch,
                target_entity_id=target_entity_id,
            ):
                return
            asset_executor.submit(key, work)
        else:
            asset_executor.submit_wait(key, work)

    @staticmethod
    def is_locale_neutral(provider: str, entity_type: str) -> bool:
        return (
            provider == "musicbrainz"
            and entity_type in MUSICBRAINZ_NEUTRAL_ENTITY_TYPES
        ) or (
            provider == "local"
            and entity_type
            in {"movie", "series", "season", "episode", "artist", "release", "track"}
        )

    def provider_locales(self, provider: str, entity_type: str) -> list[str]:
        """Return cache and repair locales for one provider entity.

        MusicBrainz audio documents have no configured-language variants. The
        empty locale is the existing neutral metadata/image bucket; the same
        normalized document is still projected to each configured catalog
        locale by ``ingest_locales``.
        """
        if self.is_locale_neutral(provider, entity_type):
            return [""]
        return self.locales()

    def ingest(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        *,
        force: bool = False,
        force_assets: bool | None = None,
        replace_metadata: bool = False,
        should_terminate=None,
        target_entity_id: str | None = None,
    ) -> list[dict]:
        if provider not in {"tmdb", "tvdb", "musicbrainz"}:
            return []
        should_terminate = should_terminate or (lambda: False)
        provider_locales = self.provider_locales(provider, entity_type)
        locales = []
        for locale in provider_locales:
            if should_terminate():
                break
            locales.append(locale)
        return list(
            self.ingest_locales(
                provider,
                entity_type,
                provider_id,
                locales,
                force=force,
                force_assets=force_assets,
                replace_metadata=replace_metadata,
                target_entity_id=target_entity_id,
            ).values()
        )

    def ingest_locales(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locales: list[str] | None = None,
        *,
        force: bool = False,
        force_assets: bool | None = None,
        replace_metadata: bool = False,
        target_entity_id: str | None = None,
        project: bool = True,
    ) -> dict[str, dict]:
        neutral = self.is_locale_neutral(provider, entity_type)
        locales = list(dict.fromkeys(self.locales() if locales is None else locales))
        if not locales:
            return {}
        if neutral and locales == [""]:
            # ``""`` is the only MusicBrainz provider/cache locale. The
            # normalized document is still projected to every configured
            # catalog locale so existing language-aware reads remain intact.
            locales = self.locales()
        unsupported = [
            locale
            for locale in locales
            if locale not in self._locales and not (neutral and locale == "")
        ]
        if unsupported:
            raise ValueError(f"Metadata language is not configured: {unsupported[0]}")
        if force_assets is None:
            force_assets = force
        fetch_locales = [""] if neutral else locales
        complete_batch = neutral or set(locales) == set(self._locales)
        with metadata_fetch_activity():
            if hasattr(self.metadata_service, "fetch_locales"):
                fetch_kwargs = {
                    "force": force,
                    # Ingestion owns projection.  Fetching a fresh document
                    # must not project it once here and then again in
                    # ingest_document below.
                    "project": False,
                }
                if target_entity_id:
                    fetch_kwargs["target_entity_id"] = target_entity_id
                try:
                    values = self.metadata_service.fetch_locales(
                        provider,
                        entity_type,
                        provider_id,
                        fetch_locales,
                        **fetch_kwargs,
                    )
                except TypeError as error:
                    # Older provider adapters and test doubles may not expose
                    # the optional projection/context switches.
                    message = str(error)
                    if "target_entity_id" in message:
                        fetch_kwargs.pop("target_entity_id", None)
                        try:
                            values = self.metadata_service.fetch_locales(
                                provider,
                                entity_type,
                                provider_id,
                                fetch_locales,
                                **fetch_kwargs,
                            )
                        except TypeError as retry_error:
                            if "project" not in str(retry_error):
                                raise
                            fetch_kwargs.pop("project", None)
                            values = self.metadata_service.fetch_locales(
                                provider,
                                entity_type,
                                provider_id,
                                fetch_locales,
                                **fetch_kwargs,
                            )
                    elif "project" in message:
                        fetch_kwargs.pop("project", None)
                        values = self.metadata_service.fetch_locales(
                            provider,
                            entity_type,
                            provider_id,
                            fetch_locales,
                            **fetch_kwargs,
                        )
                    else:
                        raise
            else:
                values = {
                    locale: self.metadata_service.fetch(
                        provider,
                        entity_type,
                        provider_id,
                        locale,
                        force=force,
                    )
                    for locale in fetch_locales
                }
        if neutral:
            normalized = values.get("") or next(iter(values.values()), None)
            if not isinstance(normalized, dict):
                raise ValueError(
                    f"MusicBrainz {entity_type} {provider_id} returned no metadata document"
                )
            values = {locale: copy.deepcopy(normalized) for locale in locales}
        elif any(not isinstance(values.get(locale), dict) for locale in locales):
            raise ValueError(
                f"{provider} {entity_type} {provider_id} returned incomplete localized metadata"
            )

        if len(locales) == 1 and not neutral:
            locale = locales[0]
            return {
                locale: self.ingest_document(
                    provider,
                    entity_type,
                    provider_id,
                    locale,
                    values[locale],
                    force_assets=force_assets,
                    replace_metadata=replace_metadata,
                    complete_batch=complete_batch,
                    target_entity_id=target_entity_id,
                    project=project,
                )
            }

        cache = getattr(self.metadata_service, "cache", None)
        db = getattr(cache, "db", None)
        if db is not None and project:
            for locale in locales:
                self._project(
                    db,
                    provider,
                    entity_type,
                    provider_id,
                    locale,
                    values[locale],
                    replace_metadata=replace_metadata,
                    target_entity_id=target_entity_id,
                )

        asset_documents = {"": values[locales[0]]} if neutral else values

        def materialize_assets() -> None:
            try:
                if self.image_ingest is not None:
                    batch_ingest = getattr(self.image_ingest, "ingest_documents", None)
                    if batch_ingest is not None:
                        image_kwargs = {
                            "force": force_assets,
                            "complete_batch": complete_batch,
                        }
                        if target_entity_id:
                            image_kwargs["target_entity_id"] = target_entity_id
                        batch_ingest(
                            provider,
                            entity_type,
                            provider_id,
                            asset_documents,
                            **image_kwargs,
                        )
                    else:
                        for locale in asset_documents:
                            image_kwargs = {
                                "force": force_assets,
                                "complete_batch": complete_batch,
                            }
                            if target_entity_id:
                                image_kwargs["target_entity_id"] = target_entity_id
                            self.image_ingest.ingest(
                                provider,
                                entity_type,
                                provider_id,
                                locale,
                                asset_documents[locale],
                                **image_kwargs,
                            )
                if self.credit_ingest is not None:
                    for locale in asset_documents:
                        self.credit_ingest.ingest(
                            provider,
                            entity_type,
                            provider_id,
                            locale,
                            asset_documents[locale],
                            force_images=force_assets,
                        )
            finally:
                self._reproject_music_assets(entity_type, target_entity_id)

        if self.image_ingest is not None or self.credit_ingest is not None:
            digest = hashlib.sha256(
                json.dumps(asset_documents, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            key = (
                provider,
                entity_type,
                provider_id,
                str(target_entity_id or ""),
                tuple(asset_documents),
                digest,
                int(force_assets),
                int(bool(complete_batch)),
            )
            self._submit_asset_work(
                key,
                materialize_assets,
                provider=provider,
                entity_type=entity_type,
                provider_id=provider_id,
                documents=asset_documents,
                force_assets=force_assets,
                complete_batch=complete_batch,
                target_entity_id=target_entity_id,
            )
        return values

    def ingest_locale(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        *,
        force: bool = False,
        force_assets: bool | None = None,
        replace_metadata: bool = False,
        target_entity_id: str | None = None,
    ) -> dict:
        if locale not in self.locales():
            raise ValueError(f"Metadata language is not configured: {locale}")
        return self.ingest_locales(
            provider,
            entity_type,
            provider_id,
            [locale],
            force=force,
            force_assets=force_assets,
            replace_metadata=replace_metadata,
            target_entity_id=target_entity_id,
        )[locale]

    def ingest_document(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        normalized: dict,
        *,
        force_assets: bool = False,
        replace_metadata: bool = False,
        complete_batch: bool | None = None,
        target_entity_id: str | None = None,
        project: bool = True,
        reproject_assets: bool = True,
    ) -> dict:
        """Materialize a normalized document, including documents cached by aggregation."""
        neutral = self.is_locale_neutral(provider, entity_type)
        if locale not in self.locales() and not (neutral and locale == ""):
            raise ValueError(f"Metadata language is not configured: {locale}")
        if complete_batch is None:
            complete_batch = neutral or len(self._locales) == 1
        asset_locale = "" if neutral else locale
        cache = getattr(self.metadata_service, "cache", None)
        db = getattr(cache, "db", None)
        if db is not None and project:
            projection_locales = (
                self.locales() if neutral and locale == "" else [locale]
            )
            for projection_locale in projection_locales:
                self._project(
                    db,
                    provider,
                    entity_type,
                    provider_id,
                    projection_locale,
                    normalized,
                    replace_metadata=replace_metadata,
                    target_entity_id=target_entity_id,
                )
        if self.image_ingest is not None or self.credit_ingest is not None:

            def materialize_assets() -> None:
                try:
                    # Cache hits also run this path so rows created before eager
                    # asset ingestion are repaired without blocking metadata.
                    if self.image_ingest is not None:
                        image_kwargs = {
                            "force": force_assets,
                            "complete_batch": complete_batch,
                        }
                        if target_entity_id:
                            image_kwargs["target_entity_id"] = target_entity_id
                        if not reproject_assets:
                            image_kwargs["project"] = False
                        self.image_ingest.ingest(
                            provider,
                            entity_type,
                            provider_id,
                            asset_locale,
                            normalized,
                            **image_kwargs,
                        )
                    if self.credit_ingest is not None:
                        self.credit_ingest.ingest(
                            provider,
                            entity_type,
                            provider_id,
                            asset_locale,
                            normalized,
                            force_images=force_assets,
                        )
                finally:
                    if reproject_assets:
                        self._reproject_music_assets(entity_type, target_entity_id)

            digest = hashlib.sha256(
                json.dumps(normalized, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            key = (
                provider,
                entity_type,
                provider_id,
                str(target_entity_id or ""),
                locale,
                digest,
                int(force_assets),
                int(bool(complete_batch)),
                int(bool(reproject_assets)),
            )
            self._submit_asset_work(
                key,
                materialize_assets,
                provider=provider,
                entity_type=entity_type,
                provider_id=provider_id,
                documents={asset_locale: normalized},
                force_assets=force_assets,
                complete_batch=complete_batch,
                target_entity_id=target_entity_id,
            )
        return normalized


class MetadataImageIngestService:
    """Materialize provider-ordered artwork winners during scan/refresh."""

    MAX_IMAGE_BYTES = 20 * 1024 * 1024
    _http_local = threading.local()
    _file_locks = tuple(threading.Lock() for _ in range(64))

    def __init__(
        self,
        cache,
        image_root: str | Path | None = None,
        downloader=None,
        encoder=None,
        hasher=None,
    ):
        self.cache = cache
        self.db = cache.db
        if image_root is None:
            db_file = getattr(self.db, "db_file", None)
            if not db_file or db_file == ":memory:":
                image_root = None
            else:
                image_root = Path(db_file).parent / "metadata-cache" / "images"
        self.image_root = Path(image_root) if image_root is not None else None
        self.downloader = downloader
        self.encoder = encoder or encode_webp_bytes
        self.hasher = hasher or blurhash_for_image

    @staticmethod
    def _source_suffix(url: str) -> str:
        suffix = Path(urlparse(url).path).suffix.lower()
        return (
            suffix
            if suffix in {".jpg", ".jpeg", ".png", ".webp", ".avif", ".svg", ".svgz"}
            else ".image"
        )

    def _target(self, url: str) -> Path | None:
        if self.image_root is None:
            return None
        name = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.image_root / f"{name}.webp"

    @classmethod
    def _file_lock(cls, target: Path):
        return cls._file_locks[hash(str(target)) % len(cls._file_locks)]

    @staticmethod
    def _validate_provider_url(value: str) -> None:
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            raise ValueError("provider image URL is not an HTTP(S) URL")
        hostname = parsed.hostname.casefold().rstrip(".")
        if hostname == "image.tmdb.org":
            source = "tmdb"
        elif hostname in {
            "artworks.thetvdb.com",
            "thetvdb.com",
            "www.thetvdb.com",
            "artworks.thetvdb.net",
        }:
            source = "tvdb"
        elif hostname in {"coverartarchive.org", "archive.org"} or hostname.endswith(
            ".archive.org"
        ):
            source = "coverartarchive"
        else:
            raise ValueError("Unrecognized provider artwork host")
        from app.metadata_plugins import permitted

        if not permitted(source):
            raise ValueError("Artwork provider disabled")
        try:
            addresses = {
                info[4][0]
                for info in socket.getaddrinfo(
                    hostname,
                    parsed.port or (443 if parsed.scheme == "https" else 80),
                    type=socket.SOCK_STREAM,
                )
            }
        except OSError as error:
            raise ValueError("provider image host could not be resolved") from error
        if not addresses:
            raise ValueError("No public artwork address")
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if (
                not ip.is_global
                or ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
            ):
                raise ValueError("provider image host resolves to a private address")

    def _download(self, url: str, target: Path) -> None:
        if self.downloader is not None:
            content = self.downloader(url)
        else:
            import httpx

            configured_timeout = float(
                os.getenv("METADATA_IMAGE_TIMEOUT_SECONDS", "20")
            )
            timeout = max(3.0, min(60.0, configured_timeout))
            client = getattr(self._http_local, "client", None)
            if client is None:
                client = self._http_local.client = httpx.Client(
                    timeout=timeout,
                    follow_redirects=False,
                    trust_env=False,
                    headers={
                        "Accept": "image/*",
                        "User-Agent": "ZenStream/metadata",
                    },
                    limits=httpx.Limits(
                        max_connections=16, max_keepalive_connections=8
                    ),
                )
            current = url
            content = bytearray()
            for _ in range(6):
                self._validate_provider_url(current)
                with client.stream("GET", current, timeout=timeout) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("provider redirect has no location")
                        current = urljoin(current, location)
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").split(
                        ";", 1
                    )[0]
                    if content_type and not content_type.startswith("image/"):
                        raise ValueError(
                            f"provider returned non-image content type {content_type}"
                        )
                    for chunk in response.iter_bytes(64 * 1024):
                        content.extend(chunk)
                        if len(content) > self.MAX_IMAGE_BYTES:
                            raise ValueError("provider image exceeds the 20 MiB limit")
                    break
            else:
                raise ValueError("provider image redirect limit exceeded")
        if not content:
            raise ValueError("provider returned an empty image")
        if len(content) > self.MAX_IMAGE_BYTES:
            raise ValueError("provider image exceeds the 20 MiB limit")
        target.parent.mkdir(parents=True, exist_ok=True)
        self.encoder(content, target, self._source_suffix(url))
        if not target.is_file() or not target.stat().st_size:
            raise RuntimeError("WebP encoder did not produce an image.")

    def _persist(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        image: dict,
        target: Path,
        blur_hash: str | None,
    ) -> None:
        record = (
            provider,
            entity_type,
            provider_id,
            image.get("language"),
            image.get("type"),
            image.get("url"),
            blur_hash,
            str(target),
        )
        if hasattr(self.cache, "put_images"):
            self.cache.put_images([record])
        else:
            self.cache.put_image(*record)

    def _blur_hash(self, url: str, target: Path, image_type: str) -> str | None:
        columns = {
            row[1] for row in self.db.execute("PRAGMA table_info(metadata_images)")
        }
        existing = (
            self.db.execute(
                "SELECT blur_hash FROM metadata_images WHERE image_url=? "
                "AND local_path=? AND blur_hash IS NOT NULL LIMIT 1",
                (url, str(target)),
            )
            if "metadata_images"
            in {
                row[0]
                for row in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            and "blur_hash" in columns
            else []
        )
        blur_hash = existing[0][0] if existing else None
        if blur_hash is None:
            try:
                blur_hash = self.hasher(target)
            except Exception as error:
                logger.warning(
                    "metadata image BlurHash encoding failed type=%s url=%s error=%s",
                    image_type,
                    url,
                    error,
                )
        return blur_hash

    def _has_ready_category(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        image_type: str,
        locale: str,
    ) -> bool:
        """Whether this provider identity still has a usable cached image."""
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "metadata_images" not in tables:
            return False
        if "catalog_artwork_selection" in tables:
            selection_columns = {
                row[1]
                for row in self.db.execute(
                    "PRAGMA table_info(catalog_artwork_selection)"
                )
            }
            if {"entity_id", "locale", "image_type", "local_path"}.issubset(
                selection_columns
            ):
                selected = self.db.execute(
                    "SELECT s.local_path FROM catalog_artwork_selection s "
                    "JOIN entity_provider_ids p ON p.entity_id=s.entity_id "
                    "WHERE p.provider=? AND p.provider_id=? AND s.locale=? "
                    "AND s.image_type=? AND s.local_path IS NOT NULL LIMIT 8",
                    (provider, provider_id, locale, image_type),
                )
                if any(_ready_file(row[0]) for row in selected):
                    return True
        columns = {
            row[1] for row in self.db.execute("PRAGMA table_info(metadata_images)")
        }
        path_clause = " AND local_path IS NOT NULL" if "local_path" in columns else ""
        rows = self.db.execute(
            "SELECT local_path FROM metadata_images WHERE provider=? AND entity_type=? "
            "AND provider_id=? AND image_type=?" + path_clause + " LIMIT 32",
            (provider, entity_type, provider_id, image_type),
        )
        if "local_path" not in columns:
            return bool(rows)
        return any(_ready_file(row[0]) for row in rows)

    def _prune_replaced(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        documents: dict[str, dict],
        outcomes: dict[str, str],
    ) -> None:
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "metadata_images" not in tables:
            return
        prefer_no_language_for_backdrop = (
            MetadataLanguageSettings().prefer_no_language_for_backdrop()
        )
        for image_type in ARTWORK_CATEGORIES:
            winners: set[str] = set()
            complete = True
            for locale, document in documents.items():
                images = (
                    document.get("images", []) if isinstance(document, dict) else []
                )
                candidates = rank_artwork_candidates(
                    images,
                    locale,
                    image_type,
                    document.get("originalLanguage"),
                    [provider],
                    include_english=any(
                        language_family(value) == "en"
                        for value in MetadataLanguageSettings().get()
                    ),
                    prefer_no_language_for_backdrop=prefer_no_language_for_backdrop,
                )
                choice = next(
                    (
                        candidate
                        for candidate in candidates[:2]
                        if outcomes.get(candidate.get("url")) == "ready"
                    ),
                    None,
                )
                if not choice or not choice.get("url"):
                    if candidates:
                        complete = False
                    continue
                url = str(choice["url"])
                winners.add(url)
            if not winners or not complete:
                continue
            rows = self.db.execute(
                "SELECT DISTINCT local_path FROM metadata_images WHERE provider=? "
                "AND entity_type=? AND provider_id=? AND image_type=? "
                "AND image_url NOT IN ("
                + ",".join("?" for _ in winners)
                + ") AND local_path IS NOT NULL",
                [provider, entity_type, provider_id, image_type, *sorted(winners)],
            )
            self.db.execute(
                "DELETE FROM metadata_images WHERE provider=? AND entity_type=? "
                "AND provider_id=? AND image_type=? AND image_url NOT IN ("
                + ",".join("?" for _ in winners)
                + ")",
                [provider, entity_type, provider_id, image_type, *sorted(winners)],
            )
            for (raw_path,) in rows:
                if not raw_path:
                    continue
                path = Path(str(raw_path))
                try:
                    path.resolve().relative_to(self.image_root.resolve())
                except (OSError, ValueError):
                    continue
                with self._file_lock(path):
                    still_referenced = self.db.execute(
                        "SELECT 1 FROM metadata_images WHERE local_path=? LIMIT 1",
                        (str(path),),
                    )
                    if not still_referenced and "catalog_artwork_selection" in tables:
                        still_referenced = self.db.execute(
                            "SELECT 1 FROM catalog_artwork_selection WHERE local_path=? LIMIT 1",
                            (str(path),),
                        )
                    if not still_referenced:
                        path.unlink(missing_ok=True)

    def documents_are_current(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        documents: dict[str, dict],
        *,
        complete_batch: bool = False,
        catalog_locales: Iterable[str] = (),
        target_entity_id: str | None = None,
    ) -> bool:
        """Return whether a provider artwork batch needs no repair work."""
        if self.image_root is None:
            return False
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "metadata_images" not in tables:
            return False
        image_columns = {
            row[1] for row in self.db.execute("PRAGMA table_info(metadata_images)")
        }
        if not {"image_url", "local_path"} <= image_columns:
            return False
        selection_columns = set()
        if target_entity_id and "catalog_artwork_selection" in tables:
            selection_columns = {
                row[1]
                for row in self.db.execute(
                    "PRAGMA table_info(catalog_artwork_selection)"
                )
            }
            if (
                not {
                    "entity_id",
                    "locale",
                    "image_type",
                    "local_path",
                }
                <= selection_columns
            ):
                selection_columns = set()
        configured = list(MetadataLanguageSettings().get())
        include_english = any(language_family(value) == "en" for value in configured)
        prefer_no_language_for_backdrop = (
            MetadataLanguageSettings().prefer_no_language_for_backdrop()
        )
        selection_locales = tuple(dict.fromkeys(catalog_locales)) or tuple(
            dict.fromkeys(configured)
        )
        expected_urls: dict[str, set[str]] = {
            image_type: set() for image_type in ARTWORK_CATEGORIES
        }
        for locale, document in documents.items():
            images = document.get("images", []) if isinstance(document, dict) else []
            if not isinstance(images, list):
                continue
            for image_type in ARTWORK_CATEGORIES:
                candidates = rank_artwork_candidates(
                    images,
                    locale,
                    image_type,
                    document.get("originalLanguage"),
                    [provider],
                    include_english=include_english,
                    prefer_no_language_for_backdrop=prefer_no_language_for_backdrop,
                )
                usable = [
                    candidate
                    for candidate in candidates[:2]
                    if isinstance(candidate.get("url"), str)
                    and urlparse(candidate["url"]).scheme in {"http", "https"}
                    and bool(urlparse(candidate["url"]).netloc)
                ]
                if not usable:
                    continue
                candidate = usable[0]
                url = str(candidate["url"])
                target = self._target(url)
                if target is None or not _ready_file(target):
                    return False
                if "blur_hash" in image_columns:
                    image_rows = self.db.execute(
                        "SELECT local_path,blur_hash FROM metadata_images "
                        "WHERE provider=? AND entity_type=? AND provider_id=? "
                        "AND image_type=? AND image_url=? LIMIT 8",
                        (
                            provider,
                            entity_type,
                            provider_id,
                            image_type,
                            url,
                        ),
                    )
                else:
                    image_rows = self.db.execute(
                        "SELECT local_path FROM metadata_images "
                        "WHERE provider=? AND entity_type=? AND provider_id=? "
                        "AND image_type=? AND image_url=? LIMIT 8",
                        (
                            provider,
                            entity_type,
                            provider_id,
                            image_type,
                            url,
                        ),
                    )
                if not image_rows:
                    return False
                if "blur_hash" in image_columns and image_type != "Logo":
                    ready_rows = [
                        row
                        for row in image_rows
                        if str(row[0]) == str(target)
                        and _ready_file(row[0])
                        and bool(row[1])
                    ]
                else:
                    ready_rows = [
                        row
                        for row in image_rows
                        if str(row[0]) == str(target) and _ready_file(row[0])
                    ]
                if not ready_rows:
                    return False
                expected_urls.setdefault(image_type, set()).add(url)
                if selection_columns:
                    for catalog_locale in selection_locales:
                        if "provider" in selection_columns:
                            selected = self.db.execute(
                                "SELECT provider,local_path FROM catalog_artwork_selection "
                                "WHERE entity_id=? AND locale=? AND image_type=? LIMIT 8",
                                (
                                    target_entity_id,
                                    catalog_locale,
                                    image_type,
                                ),
                            )
                        else:
                            selected = self.db.execute(
                                "SELECT local_path FROM catalog_artwork_selection "
                                "WHERE entity_id=? AND locale=? AND image_type=? LIMIT 8",
                                (
                                    target_entity_id,
                                    catalog_locale,
                                    image_type,
                                ),
                            )
                        if not selected:
                            return False
                        if "provider" in selection_columns:
                            selected_ready = [
                                row
                                for row in selected
                                if _ready_file(row[1])
                                and (row[0] != provider or str(row[1]) == str(target))
                            ]
                        else:
                            selected_ready = [
                                row for row in selected if _ready_file(row[0])
                            ]
                        if not selected_ready:
                            return False
        if complete_batch:
            for image_type, urls in expected_urls.items():
                existing = self.db.execute(
                    "SELECT DISTINCT image_url FROM metadata_images "
                    "WHERE provider=? AND entity_type=? AND provider_id=? "
                    "AND image_type=?",
                    (provider, entity_type, provider_id, image_type),
                )
                if {str(row[0]) for row in existing} != urls:
                    return False
        return True

    def ingest_documents(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        documents: dict[str, dict],
        *,
        force: bool = False,
        complete_batch: bool = False,
        target_entity_id: str | None = None,
        project: bool = True,
    ) -> dict[str, int]:
        """Materialize one provider winner per locale/category.

        The first provider-ordered candidate is attempted.  A single next
        candidate may be attempted after a failure, while the preferred
        candidate remains eligible for a later repair run.
        """
        from app.metadata_plugins import permitted

        if (
            self.image_root is None
            or provider == "lastfm"
            or (provider in {"tmdb", "tvdb", "musicbrainz"} and not permitted(provider))
        ):
            return {"ready": 0, "failed": 0, "skipped": 0}
        ready = failed = skipped = 0
        outcomes: dict[str, str] = {}
        preserved: dict[str, set[str]] = {}
        retry_locales: set[str] = set()
        prefer_no_language_for_backdrop = (
            MetadataLanguageSettings().prefer_no_language_for_backdrop()
        )
        for locale, document in documents.items():
            images = document.get("images", []) if isinstance(document, dict) else []
            if not isinstance(images, list):
                continue
            for image_type in ARTWORK_CATEGORIES:
                candidates = rank_artwork_candidates(
                    images,
                    locale,
                    image_type,
                    document.get("originalLanguage"),
                    [provider],
                    include_english=any(
                        language_family(value) == "en"
                        for value in MetadataLanguageSettings().get()
                    ),
                    prefer_no_language_for_backdrop=prefer_no_language_for_backdrop,
                )
                if not candidates:
                    continue
                had_ready = self._has_ready_category(
                    provider, entity_type, provider_id, image_type, locale
                )
                download_failed = False
                for candidate in candidates[:2]:
                    url = candidate.get("url")
                    if not isinstance(url, str):
                        continue
                    parsed = urlparse(url)
                    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                        continue
                    outcome = outcomes.get(url)
                    if outcome == "failed":
                        download_failed = True
                        if candidate is candidates[0] and had_ready:
                            preserved.setdefault(locale, set()).add(image_type)
                        continue
                    target = self._target(url)
                    if target is None:
                        continue
                    if (
                        outcome == "ready"
                        and target.is_file()
                        and target.stat().st_size > 0
                    ):
                        skipped += 1
                        self._persist(
                            provider,
                            entity_type,
                            provider_id,
                            candidate,
                            target,
                            self._blur_hash(
                                url, target, str(candidate.get("type") or image_type)
                            ),
                        )
                        outcomes[url] = "ready"
                        break
                    try:
                        with self._file_lock(target):
                            exists = target.is_file() and target.stat().st_size > 0
                            if not force and exists:
                                skipped += 1
                            else:
                                self._download(url, target)
                                ready += 1
                            outcomes[url] = "ready"
                        blur_hash = self._blur_hash(
                            url, target, str(candidate.get("type") or image_type)
                        )
                        self._persist(
                            provider,
                            entity_type,
                            provider_id,
                            candidate,
                            target,
                            blur_hash,
                        )
                        outcomes[url] = "ready"
                        break
                    except Exception as error:
                        download_failed = True
                        outcomes[url] = "failed"
                        failed += 1
                        if candidate is candidates[0] and had_ready:
                            preserved.setdefault(locale, set()).add(image_type)
                        logger.warning(
                            "metadata image ingest failed provider=%s entity_type=%s provider_id=%s locale=%s type=%s url=%s error=%s",
                            provider,
                            entity_type,
                            provider_id,
                            locale,
                            image_type,
                            url,
                            error,
                        )
                else:
                    if download_failed:
                        retry_locales.add(locale)
                # A failed preferred candidate may have a ready fallback, but
                # never fan out through the full provider candidate list.

        if project:
            projection = MetadataSearchProjection(self.db)
            projection_tables = {
                row[0]
                for row in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if (
                target_entity_id
                and {
                    "catalog_item_projection",
                    "catalog_artwork_selection",
                }
                <= projection_tables
            ):
                # Metadata projection already ran before background artwork
                # work. Rebuild only artwork selections here so image
                # completion does not rewrite titles, search grams, genres,
                # or the full payload.
                projection.reproject_entity_artwork(target_entity_id)
            else:
                for locale, document in documents.items():
                    projection.project(
                        provider,
                        entity_type,
                        provider_id,
                        locale,
                        document,
                        preserve_artwork=preserved.get(locale),
                        target_entity_id=target_entity_id,
                    )
        # Pruning is safe only when the caller supplied the complete
        # configured-locale document batch.  A single-locale replay from a
        # multi-locale configuration must remain non-destructive, otherwise
        # another locale's ready artwork could be mistaken for an obsolete
        # alternate.
        if complete_batch:
            self._prune_replaced(
                provider, entity_type, provider_id, documents, outcomes
            )
        if retry_locales:
            self._queue_artwork_recovery(
                provider, entity_type, provider_id, retry_locales
            )
        return {"ready": ready, "failed": failed, "skipped": skipped}

    def _queue_artwork_recovery(
        self, provider: str, entity_type: str, provider_id: str, locales: set[str]
    ) -> None:
        if provider not in {"tmdb", "tvdb", "musicbrainz"}:
            return
        if not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata_missing_state'"
        ):
            return
        if provider == "musicbrainz":
            if entity_type in MUSICBRAINZ_NEUTRAL_ENTITY_TYPES:
                locales = {""}
            if entity_type == "recording":
                entity_type = "track"
        timestamp = iso_now()
        with self.db.transaction() as cursor:
            cursor.executemany(
                "INSERT INTO metadata_missing_state("
                "provider,entity_type,provider_id,locale,state,attempts,error,created_at,updated_at"
                ") VALUES(?,?,?,?,'queued',0,?,?,?) "
                "ON CONFLICT(provider,entity_type,provider_id,locale) DO UPDATE SET "
                "state='queued',attempts=0,next_attempt_at=NULL,source_job_id=NULL,"
                "error=excluded.error,updated_at=excluded.updated_at "
                "WHERE metadata_missing_state.state='completed'",
                [
                    (
                        provider,
                        entity_type,
                        provider_id,
                        locale,
                        "Provider artwork could not be downloaded",
                        timestamp,
                        timestamp,
                    )
                    for locale in sorted(locales)
                ],
            )

    def ingest(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        document: dict,
        *,
        force: bool = False,
        complete_batch: bool = False,
        target_entity_id: str | None = None,
        project: bool = True,
    ) -> dict[str, int]:
        return self.ingest_documents(
            provider,
            entity_type,
            provider_id,
            {locale: document},
            force=force,
            complete_batch=complete_batch,
            target_entity_id=target_entity_id,
            project=project,
        )


class PersonCreditIngestService:
    """Materialize primary-provider video credits and their cached portraits."""

    def __init__(self, cache, image_root: str | Path | None = None):
        self.cache = cache
        self.db = cache.db
        db_file = getattr(self.db, "db_file", None)
        self.image_root = (
            Path(image_root)
            if image_root is not None
            else Path(db_file).parent / "people-cache"
            if db_file and db_file != ":memory:"
            else None
        )
        self.images = MetadataImageIngestService(cache, image_root=self.image_root)

    def _tables_ready(self) -> bool:
        names = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        return {"people", "person_localizations", "entity_person_credits"} <= names

    @staticmethod
    def _records(document: dict) -> list[tuple[str, int, dict]]:
        credits = document.get("credits") if isinstance(document, dict) else None
        if not isinstance(credits, dict):
            return []
        values = []
        for credit_type in ("cast", "crew"):
            source = credits.get(credit_type)
            if not isinstance(source, list):
                continue
            for index, record in enumerate(source):
                if isinstance(record, dict) and str(record.get("name") or "").strip():
                    values.append((credit_type, index, record))
        return values

    def _portrait(self, person_id: str, image_url: object, force: bool = False):
        if not isinstance(image_url, str) or not image_url:
            return None
        parsed = urlparse(image_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or self.image_root is None
        ):
            return None
        target = self.images._target(image_url)
        if target is None:
            return None
        try:
            current = self.db.execute(
                "SELECT image_url,local_path,image_blur_hash FROM people WHERE id=?",
                (person_id,),
            )
            if (
                not force
                and current
                and current[0][0] == image_url
                and current[0][1] == str(target)
                and current[0][2]
                and target.is_file()
                and target.stat().st_size
            ):
                return None
            with self.images._file_lock(target):
                if force or not target.is_file() or not target.stat().st_size:
                    self.images._download(image_url, target)
            blur_hash = (
                current[0][2]
                if not force and current and current[0][0] == image_url
                else None
            )
            try:
                if blur_hash is None:
                    blur_hash = self.images.hasher(target)
            except Exception as error:
                logger.warning(
                    "person portrait BlurHash encoding failed url=%s error=%s",
                    image_url,
                    error,
                )
            return (image_url, str(target), blur_hash, iso_now(), person_id)
        except Exception as error:
            logger.warning(
                "person portrait ingest failed person_id=%s url=%s error=%s",
                person_id,
                image_url,
                error,
            )
            return None

    @staticmethod
    def _person_id(cursor, provider: str, identity: str, name: str, locale: str) -> str:
        rows = cursor.execute(
            "SELECT id FROM people WHERE provider=? AND provider_person_id=?",
            (provider, identity),
        ).fetchall()
        person_id = rows[0][0] if rows else str(uuid.uuid4())
        now = iso_now()
        if rows:
            cursor.execute(
                "UPDATE people SET updated_at=? WHERE id=?", (now, person_id)
            )
        else:
            cursor.execute(
                "INSERT INTO people(id,provider,provider_person_id,created_at,updated_at) VALUES(?,?,?,?,?)",
                (person_id, provider, identity, now, now),
            )
        cursor.execute(
            "INSERT INTO person_localizations(person_id,locale,name,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(person_id,locale) DO UPDATE SET name=excluded.name,updated_at=excluded.updated_at",
            (person_id, locale, name, now),
        )
        return person_id

    def ingest(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        document: dict,
        *,
        force_images: bool = False,
    ) -> None:
        if provider not in {"tmdb", "tvdb"} or entity_type not in {
            "movie",
            "series",
            "season",
            "episode",
        }:
            return
        if not self._tables_ready():
            return
        normalized_records = []
        for credit_type, fallback_order, record in self._records(document):
            name = str(record.get("name") or "").strip()
            source_id = str(record.get("id") or "").strip()
            role = str(record.get("role") or "").strip() or None
            department = str(record.get("department") or "").strip() or None
            order = record.get("order", fallback_order)
            try:
                order = int(order)
            except (TypeError, ValueError):
                order = fallback_order
            normalized_records.append(
                (
                    credit_type,
                    fallback_order,
                    name,
                    source_id,
                    role,
                    department,
                    order,
                    record.get("imageUrl"),
                )
            )
        entity_ids = [
            row[0]
            for row in self.db.execute(
                "SELECT p.entity_id FROM entity_provider_ids p JOIN library_entities e ON e.id=p.entity_id "
                "WHERE p.provider=? AND p.provider_id=? AND p.is_primary=1 AND e.entity_type=?",
                (provider, provider_id, entity_type),
            )
        ]
        prepared_by_entity = {}
        for entity_id in entity_ids:
            prepared_by_entity[entity_id] = [
                (
                    str(uuid.uuid4()),
                    credit_type,
                    name,
                    source_id
                    or "credit:"
                    + hashlib.sha256(
                        f"{entity_id}|{locale}|{credit_type}|{fallback_order}|{name}|{role or ''}".encode()
                    ).hexdigest(),
                    role,
                    department,
                    order,
                    image_url,
                )
                for (
                    credit_type,
                    fallback_order,
                    name,
                    source_id,
                    role,
                    department,
                    order,
                    image_url,
                ) in normalized_records
            ]
        portraits = []
        for entity_id in entity_ids:
            with self.db.transaction() as cursor:
                credits = []
                for (
                    credit_id,
                    credit_type,
                    name,
                    identity,
                    role,
                    department,
                    order,
                    image_url,
                ) in prepared_by_entity[entity_id]:
                    person_id = self._person_id(
                        cursor, provider, identity, name, locale
                    )
                    portraits.append((person_id, image_url))
                    credits.append(
                        (
                            credit_id,
                            entity_id,
                            person_id,
                            provider,
                            locale,
                            credit_type,
                            role,
                            department,
                            order,
                        )
                    )
                cursor.execute(
                    "DELETE FROM entity_person_credits WHERE entity_id=? AND provider=? AND locale=?",
                    (entity_id, provider, locale),
                )
                cursor.executemany(
                    "INSERT INTO entity_person_credits(id,entity_id,person_id,provider,locale,credit_type,role,department,credit_order) VALUES(?,?,?,?,?,?,?,?,?)",
                    credits,
                )
        updates = [
            update
            for person_id, image_url in portraits
            if (update := self._portrait(person_id, image_url, force=force_images))
            is not None
        ]
        if updates:
            with self.db.transaction() as cursor:
                cursor.executemany(
                    "UPDATE people SET image_url=?,local_path=?,image_blur_hash=?,updated_at=? WHERE id=?",
                    updates,
                )
