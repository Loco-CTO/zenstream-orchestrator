"""Authorized, online-only artist artwork from an explicit MusicBrainz link."""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from app import licensed_artwork

API_HOST = "api.deezer.com"
CDN_HOSTS = frozenset(
    {"cdn-images.dzcdn.net", "cdns-images.dzcdn.net", "e-cdns-images.dzcdn.net"}
)
RELATION_ID_FIELD = "_deezerArtistRelationshipId"
NAME = "deezer"
_PROFILE = re.compile(
    r"https?://(?:www\.)?deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?artist/([1-9][0-9]{0,18})/?",
    re.IGNORECASE,
)
_RELATIONS = frozenset({"free streaming", "streaming", "other databases"})
_JSON_LIMIT = 64 * 1024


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


class DeezerArtwork(licensed_artwork.ArtworkLookup):
    provider = NAME

    def resolve_picture(self, client, artist_id: int) -> tuple[str, str] | None:
        if not valid_id(artist_id):
            return None
        document = self._get(
            client,
            f"https://{API_HOST}/artist/{artist_id}",
            _JSON_LIMIT,
            "application/json",
        )
        if not document:
            return None
        payload = json.loads(document[0])
        if (
            not isinstance(payload, dict)
            or not valid_id(payload.get("id"))
            or payload["id"] != artist_id
        ):
            return None
        if picture := _artist_image_url(payload.get("picture_medium")):
            return picture, licensed_artwork.IMAGE_ACCEPT
        return None


lookup = DeezerArtwork()
