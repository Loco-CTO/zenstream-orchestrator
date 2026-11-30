"""UtaiteDB pictures with exact, operator-approved image reuse rights."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from app import licensed_artwork

SOURCE_QUERY = "utaitedb"
RELATION_ID_FIELD = "_utaiteArtistRelationshipId"
MANIFEST_ENV = "ZENSTREAM_UTAITE_ARTWORK_APPROVALS"
_MUSICBRAINZ_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_PICTURE_HOSTS = frozenset({"utaitedb.net", "static.utaitedb.net"})
_TIMEOUT = 3.0


def _picture_url(value: object) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 512:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (
        parsed.scheme == "https"
        and parsed.netloc in _PICTURE_HOSTS
        and re.fullmatch(r"/[A-Za-z0-9/_-]+\.(?i:jpg|jpeg|png|webp)", parsed.path)
        and "//" not in parsed.path
        and value == f"https://{parsed.netloc}{parsed.path}"
    ):
        return value
    return None


def _text(value: object) -> str | None:
    if (
        isinstance(value, str)
        and value.strip()
        and len(value) <= 240
        and value.isprintable()
    ):
        return value.strip()
    return None


@dataclass(frozen=True)
class Approval:
    musicbrainz_id: str
    artist_id: int
    picture_url: str
    mime: str
    sha256: str
    credit: str
    expires: date

    @property
    def cache_key(self) -> str:
        return f"{self.musicbrainz_id}:{self.artist_id}:{self.picture_url}:{self.mime}:{self.sha256}"

    @property
    def active(self) -> bool:
        return datetime.now(UTC).date() < self.expires


@lru_cache(maxsize=1)
def _parse_manifest(raw: str) -> dict[str, Approval]:
    """Reject malformed, incomplete and ambiguous authorization manifests."""
    if not raw or len(raw) > 32 * 1024:
        return {}
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(values, list) or len(values) > 100:
        return {}
    approvals = {}
    artists = set()
    for item in values:
        if not isinstance(item, dict) or not _text(item.get("permissionReference")):
            return {}
        mbid = item.get("musicbrainzId")
        artist_id = item.get("utaiteArtistId")
        mime = item.get("mime")
        digest = item.get("sha256")
        credit = _text(item.get("credit"))
        picture_url = _picture_url(item.get("pictureUrl"))
        expiry = item.get("expiresOn")
        if (
            not isinstance(mbid, str)
            or not _MUSICBRAINZ_ID.fullmatch(mbid)
            or mbid in approvals
            or type(artist_id) is not int
            or not 0 < artist_id <= 2**31 - 1
            or artist_id in artists
            or not isinstance(mime, str)
            or mime not in licensed_artwork.MIME_SUFFIXES
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not credit
            or not picture_url
            or not isinstance(expiry, str)
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expiry)
        ):
            return {}
        try:
            expires = date.fromisoformat(expiry)
        except ValueError:
            return {}
        approvals[mbid] = Approval(
            mbid, artist_id, picture_url, mime, digest, credit, expires
        )
        artists.add(artist_id)
    return approvals


def approval_for(musicbrainz_id: str) -> Approval | None:
    approval = _parse_manifest(os.getenv(MANIFEST_ENV, "")).get(musicbrainz_id)
    return approval if approval and approval.active else None


class ArtworkLookup:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._transport = transport
        self._lock = threading.Lock()
        self._retry_at = 0.0
        self._artist_retry: dict[str, float] = {}

    def get(
        self, approval: Approval, db_file: str | Path | None
    ) -> tuple[bytes, str] | None:
        if approval_for(approval.musicbrainz_id) != approval:
            return None
        target = licensed_artwork.cache_path(db_file, SOURCE_QUERY, approval.cache_key)
        if target is None:
            return None
        if cached := licensed_artwork.read_image(target, sha256=approval.sha256):
            return cached if cached[1] == approval.mime else None
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if cached := licensed_artwork.read_image(target, sha256=approval.sha256):
                return cached if cached[1] == approval.mime else None
            now = time.monotonic()
            if now < max(
                self._retry_at, self._artist_retry.get(approval.musicbrainz_id, 0)
            ):
                return None
            # Bound failed lookups (including absent/changed pictures) without persisting anything.
            self._artist_retry[approval.musicbrainz_id] = now + 60
            if len(self._artist_retry) > 100:
                self._artist_retry.pop(next(iter(self._artist_retry)))
            with httpx.Client(
                timeout=_TIMEOUT, transport=self._transport, trust_env=False
            ) as client:
                document = self._get(
                    client,
                    f"https://utaitedb.net/api/artists/{approval.artist_id}?fields=MainPicture",
                    128 * 1024,
                    "application/json",
                )
                if not document:
                    return None
                artist = json.loads(document)
                if (
                    not isinstance(artist, dict)
                    or type(artist.get("id")) is not int
                    or artist["id"] != approval.artist_id
                    or artist.get("deleted")
                    or artist.get("mergedTo")
                ):
                    return None
                picture = artist.get("mainPicture")
                if (
                    not isinstance(picture, dict)
                    or picture.get("urlOriginal") != approval.picture_url
                    or picture.get("mime") != approval.mime
                ):
                    return None
                client.cookies.clear()
                data = self._get(
                    client,
                    approval.picture_url,
                    licensed_artwork.IMAGE_LIMIT,
                    approval.mime,
                )
                if (
                    not data
                    or hashlib.sha256(data).hexdigest() != approval.sha256
                    or not licensed_artwork.accepted_image(approval.mime, data)
                    or approval_for(approval.musicbrainz_id) != approval
                ):
                    return None
                image = (data, approval.mime)
                return image if licensed_artwork.write_image(target, image) else None
        except (httpx.HTTPError, ValueError, RecursionError):
            return None
        finally:
            self._lock.release()

    def _get(
        self, client: httpx.Client, url: str, limit: int, mime: str
    ) -> bytes | None:
        deadline = time.monotonic() + _TIMEOUT
        with client.stream(
            "GET",
            url,
            headers={"Accept": mime, "Accept-Encoding": "identity"},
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
                or response.headers.get("content-type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
                != mime
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                return None
            body = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline or len(body) + len(chunk) > limit:
                    return None
                body.extend(chunk)
        return bytes(body)


lookup = ArtworkLookup()
