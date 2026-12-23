"""Optional UtaiteDB text enrichment for explicitly linked MusicBrainz artists."""

from __future__ import annotations

import copy
import json
import re
import threading
import time

import httpx
from app.server_settings import current
from version import __version__

_BASE_URL = "https://utaitedb.net"
_PROFILE = re.compile(
    r"https?://(?:www\.)?utaitedb\.net/Ar/([1-9][0-9]{0,9})/?", re.IGNORECASE
)
_LANGUAGES = {"Japanese": "ja", "Romaji": "ja-Latn", "English": "en"}
_TIMEOUT = 3.0
_MAX_RESPONSE_BYTES = 128 * 1024


def enabled() -> bool:
    return current("utaiteMetadata")


def linked_artist_id(payload: dict, musicbrainz_id: str) -> int | None:
    """Trust only a single exact artist relationship from the requested MBID."""
    if payload.get("id") != musicbrainz_id:
        return None
    relations = payload.get("relations")
    if not isinstance(relations, list):
        return None
    ids = set()
    for relation in relations:
        if (
            not isinstance(relation, dict)
            or relation.get("type") != "other databases"
            or relation.get("ended")
        ):
            continue
        url = relation.get("url")
        resource = url.get("resource") if isinstance(url, dict) else None
        if isinstance(resource, str) and (match := _PROFILE.fullmatch(resource)):
            artist_id = int(match[1])
            if artist_id <= 2**31 - 1:
                ids.add(artist_id)
    return next(iter(ids)) if len(ids) == 1 else None


def _artist_metadata(payload: object, artist_id: int) -> dict | None:
    if (
        not isinstance(payload, dict)
        or type(payload.get("id")) is not int
        or payload["id"] != artist_id
        or payload.get("deleted")
        or payload.get("mergedTo")
    ):
        return None

    aliases: list[dict] = []
    seen_aliases: set[tuple[str, str]] = set()
    names = payload.get("names")
    for name in names if isinstance(names, list) else []:
        if not isinstance(name, dict):
            continue
        language = name.get("language")
        value = name.get("value")
        if not isinstance(language, str) or not isinstance(value, str):
            continue
        language = _LANGUAGES.get(language)
        value = value.strip()
        if not language or not (1 <= len(value) <= 160) or not value.isprintable():
            continue
        key = (language, value.casefold())
        if key not in seen_aliases:
            aliases.append({"name": value, "language": language})
            seen_aliases.add(key)
            if len(aliases) >= 24:
                break

    return {
        "source": "utaitedb",
        "artistId": artist_id,
        "profileUrl": f"{_BASE_URL}/Ar/{artist_id}",
        "aliases": aliases,
    }


class ArtistLookup:
    """A small shared cache and one in-flight optional lookup per process."""

    def __init__(self, client: httpx.Client | None = None):
        self._client = client
        self._lock = threading.Lock()
        self._cache: dict[int, tuple[float, dict | None]] = {}
        self._retry_at = 0.0

    def get(self, artist_id: int) -> dict | None:
        if not self._lock.acquire(timeout=_TIMEOUT):
            return None
        try:
            now = time.monotonic()
            cached = self._cache.get(artist_id)
            if cached and cached[0] > now:
                return copy.deepcopy(cached[1])
            if now < self._retry_at:
                return None
            if self._client is None:
                self._client = httpx.Client(
                    timeout=_TIMEOUT,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": f"ZenStream/{__version__}",
                    },
                )
            try:
                result = self._fetch(artist_id)
            except (httpx.HTTPError, ValueError, RecursionError):
                from app.metadata_plugins import observe

                observe("utaitedb", 0)
                result = None
            self._cache[artist_id] = (
                time.monotonic() + (86400 if result is not None else 900),
                result,
            )
            while len(self._cache) > 256:
                self._cache.pop(next(iter(self._cache)))
            return copy.deepcopy(result)
        finally:
            self._lock.release()

    def _fetch(self, artist_id: int) -> dict | None:
        if self._client is None:
            return None
        from app.metadata_plugins import observe

        deadline = time.monotonic() + _TIMEOUT
        with self._client.stream(
            "GET",
            f"{_BASE_URL}/api/artists/{artist_id}",
            params={"fields": "Names"},
            follow_redirects=False,
        ) as response:
            observe("utaitedb", response.status_code)
            if response.status_code == 429:
                try:
                    delay = min(86400, int(response.headers.get("retry-after", "60")))
                except ValueError:
                    delay = 60
                self._retry_at = time.monotonic() + max(60, delay)
                return None
            if response.status_code != 200:
                return None
            body = bytearray()
            for chunk in response.iter_bytes():
                if (
                    time.monotonic() > deadline
                    or len(body) + len(chunk) > _MAX_RESPONSE_BYTES
                ):
                    return None
                body.extend(chunk)
        result = _artist_metadata(json.loads(body), artist_id)
        if not result:
            observe("utaitedb", 0)
        return result


artist_lookup = ArtistLookup()
