"""Original artist pictures from explicitly linked UtaiteDB profiles."""

import json
import re
from urllib.parse import urlsplit

from app import licensed_artwork

NAME = "utaitedb"
RELATION_ID_FIELD = "_utaiteArtistRelationshipId"
_PICTURE_HOSTS = frozenset({"utaitedb.net", "static.utaitedb.net"})


def valid_id(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**31 - 1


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


class UtaiteArtwork(licensed_artwork.ArtworkLookup):
    provider = NAME

    def resolve_picture(self, client, artist_id: int) -> tuple[str, str] | None:
        if not valid_id(artist_id):
            return None
        result = self._get(
            client,
            f"https://utaitedb.net/api/artists/{artist_id}?fields=MainPicture",
            128 * 1024,
            "application/json",
        )
        if not result:
            return None
        artist = json.loads(result[0])
        if (
            not isinstance(artist, dict)
            or not valid_id(artist.get("id"))
            or artist["id"] != artist_id
            or artist.get("deleted")
            or artist.get("mergedTo")
        ):
            return None
        picture = artist.get("mainPicture")
        if isinstance(picture, dict) and (
            url := _picture_url(picture.get("urlOriginal"))
        ):
            mime = picture.get("mime")
            if isinstance(mime, str) and mime in licensed_artwork.MIME_SUFFIXES:
                return url, mime
        return None


lookup = UtaiteArtwork()
