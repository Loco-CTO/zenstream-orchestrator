"""Authorized, online-only artist artwork from an explicit MusicBrainz link."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from app import licensed_artwork

API_HOST = "api.deezer.com"
CDN_HOSTS = frozenset(
    {"cdn-images.dzcdn.net", "cdns-images.dzcdn.net", "e-cdns-images.dzcdn.net"}
)
RELATION_ID_FIELD = "_deezerArtistRelationshipId"
SOURCE_QUERY = "deezer"
_PROFILE = re.compile(
    r"https?://(?:www\.)?deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?artist/([1-9][0-9]{0,18})/?",
    re.IGNORECASE,
)
_RELATIONS = frozenset({"free streaming", "streaming", "other databases"})
_TIMEOUT = 3.0
_JSON_LIMIT = 64 * 1024


def authorized() -> bool:
    """Require operator confirmation that permission covers the actual use."""
    return os.getenv("ZENSTREAM_DEEZER_ARTWORK_AUTHORIZED", "").strip() == "1"


def storage_allowed() -> bool:
    return (
        authorized()
        and os.getenv("ZENSTREAM_DEEZER_ARTWORK_STORAGE_AUTHORIZED", "").strip() == "1"
    )


def valid_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def linked_artist_id(payload: dict, musicbrainz_id: str) -> int | None:
    """Accept only one active artist-profile relationship of the exact MBID."""
    if payload.get("id") != musicbrainz_id:
        return None
    relations = payload.get("relations")
    if not isinstance(relations, list):
        return None
    ids = set()
    for relation in relations:
        if not isinstance(relation, dict) or relation.get("ended"):
            continue
        relation_type = relation.get("type")
        if not isinstance(relation_type, str) or relation_type not in _RELATIONS:
            continue
        url = relation.get("url")
        resource = url.get("resource") if isinstance(url, dict) else None
        if isinstance(resource, str) and (match := _PROFILE.fullmatch(resource)):
            artist_id = int(match[1])
            if valid_id(artist_id):
                ids.add(artist_id)
    return next(iter(ids)) if len(ids) == 1 else None


def _artist_image_url(value: object) -> str | None:
    if not isinstance(value, str) or not (1 <= len(value) <= 512):
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme == "https"
            and parsed.netloc in CDN_HOSTS
            and not parsed.fragment
            and not parsed.query
            and re.fullmatch(
                r"/images/artist/[A-Fa-f0-9]{32}/[0-9A-Za-z-]+\.(?:jpg|jpeg|png|webp)",
                parsed.path,
            )
            and value == f"https://{parsed.netloc}{parsed.path}"
        ):
            return value
    except ValueError:
        pass
    return None


class DeezerArtwork:
    """Fetch at most one explicitly linked image in-flight."""

    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._transport = transport
        self._lock = threading.Lock()
        self._retry_at = 0.0

    def get(
        self, artist_id: int, *, db_file: str | Path | None = None
    ) -> tuple[bytes, str] | None:
        if not authorized() or not valid_id(artist_id):
            return None
        target = (
            licensed_artwork.cache_path(db_file, SOURCE_QUERY, str(artist_id))
            if storage_allowed()
            else None
        )
        if cached := licensed_artwork.read_image(target):
            return cached
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if cached := licensed_artwork.read_image(target):
                return cached
            if time.monotonic() < self._retry_at:
                return None
            with httpx.Client(
                timeout=_TIMEOUT, transport=self._transport, trust_env=False
            ) as client:
                document = self._get(
                    client,
                    f"https://{API_HOST}/artist/{artist_id}",
                    _JSON_LIMIT,
                    "application/json",
                )
                if not document or document[1] != "application/json":
                    return None
                payload = json.loads(document[0])
                if (
                    not isinstance(payload, dict)
                    or not valid_id(payload.get("id"))
                    or payload["id"] != artist_id
                ):
                    return None
                picture = _artist_image_url(payload.get("picture_medium"))
                if not picture:
                    return None
                # Even vendor cookies from the first response don't travel to the image host.
                client.cookies.clear()
                image = self._get(
                    client,
                    picture,
                    licensed_artwork.IMAGE_LIMIT,
                    licensed_artwork.IMAGE_ACCEPT,
                )
                if not image or not licensed_artwork.accepted_image(image[1], image[0]):
                    return None
                if target is not None and storage_allowed():
                    licensed_artwork.write_image(target, image)
                return image
        except (httpx.HTTPError, ValueError, RecursionError):
            return None
        finally:
            self._lock.release()

    def _get(
        self, client: httpx.Client, url: str, limit: int, accept: str
    ) -> tuple[bytes, str] | None:
        deadline = time.monotonic() + _TIMEOUT
        # Don't pass through request credentials, Referer, cookies or Range headers.
        with client.stream(
            "GET",
            url,
            headers={"Accept": accept, "Accept-Encoding": "identity"},
            follow_redirects=False,
        ) as response:
            if response.status_code == 429:
                try:
                    delay = min(86400, int(response.headers.get("retry-after", "60")))
                except ValueError:
                    delay = 60
                self._retry_at = time.monotonic() + max(60, delay)
            if (
                response.status_code != 200
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                return None
            content_type = (
                response.headers.get("content-type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            if content_type not in accept.split(", "):
                return None
            body = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline or len(body) + len(chunk) > limit:
                    return None
                body.extend(chunk)
        return bytes(body), content_type


lookup = DeezerArtwork()
