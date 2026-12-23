"""Cache original provider artist artwork and validate all network inputs."""

import hashlib
import os
import re
import tempfile
import threading
import time
from pathlib import Path

import httpx
from app.models.artist_artwork import ArtistArtworkSettings

IMAGE_LIMIT = 2 * 1024 * 1024
MIME_SUFFIXES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
IMAGE_ACCEPT = ", ".join(MIME_SUFFIXES)
ARTIST_PROVIDERS = frozenset({"deezer", "utaitedb"})
VERSION_PATTERN = re.compile(r"artist-([a-f0-9]{64})")
_TIMEOUT = 3.0


def cache_path(
    db_file: str | os.PathLike | None, provider: str, artist_id: int
) -> Path | None:
    if not db_file or db_file == ":memory:":
        return None
    # A dedicated subdirectory retains original bytes outside the transformed
    # projection's sweep, while remaining in the existing artwork data root.
    return (
        Path(db_file).parent / "metadata-cache" / "images" / provider / str(artist_id)
    )


def accepted_image(content_type: str, body: bytes) -> bool:
    if not body or len(body) > IMAGE_LIMIT:
        return False
    if content_type == "image/jpeg":
        return (
            len(body) > 16
            and body.startswith(b"\xff\xd8\xff")
            and body.endswith(b"\xff\xd9")
        )
    if content_type == "image/png":
        return body.startswith(b"\x89PNG\r\n\x1a\n") and body.endswith(
            b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
        )
    if content_type == "image/webp":
        return (
            len(body) >= 20
            and body.startswith(b"RIFF")
            and body[8:12] == b"WEBP"
            and int.from_bytes(body[4:8], "little") + 8 == len(body)
        )
    return False


def _stored(target: Path | None, version: str | None = None):
    if target is None:
        return
    try:
        for path in sorted(target.iterdir()):
            value = path.stem
            if (
                version is not None and version != value
            ) or not VERSION_PATTERN.fullmatch(value):
                continue
            if (
                path.is_symlink()
                or not path.is_file()
                or not (0 < path.stat().st_size <= IMAGE_LIMIT)
            ):
                continue
            for mime, suffix in MIME_SUFFIXES.items():
                if path.suffix == f".{suffix}":
                    yield path, value, mime
    except OSError:
        return


def _cached(target: Path | None, version: str | None):
    for path, value, mime in _stored(target, version):
        try:
            with path.open("rb") as file:
                data = file.read(IMAGE_LIMIT + 1)
            if accepted_image(mime, data) and _version(data) == value:
                return data, mime, value
            path.unlink(missing_ok=True)
        except OSError:
            continue
    return None


def _version(data: bytes) -> str:
    return "artist-" + hashlib.sha256(data).hexdigest()


def _write(target: Path, image: tuple[bytes, str]) -> str | None:
    data, mime = image
    version = _version(data)
    path = target / f"{version}.{MIME_SUFFIXES[mime]}"
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        temporary.replace(path)
        return version
    except OSError:
        return None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


class ArtworkLookup:
    provider: str

    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._transport = transport
        self._lock = threading.Lock()
        self._retry_at = 0.0
        self._artist_retry: dict[int, float] = {}

    def cached_version(self, db, artist_id: int) -> str | None:
        return next(
            (
                value
                for _, value, _ in _stored(
                    cache_path(db.db_file, self.provider, artist_id)
                )
            ),
            None,
        )

    def get(self, artist_id: int, db, *, version: str | None = None):
        settings = ArtistArtworkSettings(db)
        target = cache_path(db.db_file, self.provider, artist_id)
        if target is None or not settings.get()[self.provider]:
            return None
        if stored := _cached(target, version):
            return stored
        # Specific URLs are immutable: never fetch or substitute different bytes.
        if version is not None or not self._lock.acquire(blocking=False):
            return None
        try:
            if stored := _cached(target, None):
                return stored
            now = time.monotonic()
            if now < max(self._retry_at, self._artist_retry.get(artist_id, 0)):
                return None
            self._artist_retry[artist_id] = now + 60
            if len(self._artist_retry) > 100:
                self._artist_retry.pop(next(iter(self._artist_retry)))
            with httpx.Client(
                timeout=_TIMEOUT, transport=self._transport, trust_env=False
            ) as client:
                picture = self.resolve_picture(client, artist_id)
                if not picture:
                    return None
                picture_url, accept = picture
                if not settings.get()[self.provider]:
                    return None
                client.cookies.clear()
                image = self._get(client, picture_url, IMAGE_LIMIT, accept)
                if (
                    image
                    and accepted_image(image[1], image[0])
                    and settings.get()[self.provider]
                    and (saved_version := _write(target, image))
                ):
                    return *image, saved_version
                return None
        except (httpx.HTTPError, ValueError, RecursionError):
            return None
        finally:
            self._lock.release()

    def _get(self, client: httpx.Client, url: str, limit: int, accept: str):
        deadline = time.monotonic() + _TIMEOUT
        with client.stream(
            "GET",
            url,
            headers={"Accept": accept, "Accept-Encoding": "identity"},
            follow_redirects=False,
        ) as response:
            from app.metadata_plugins import observe

            observe(self.provider, response.status_code)
            if response.status_code == 429:
                try:
                    delay = min(86400, int(response.headers.get("retry-after", "60")))
                except ValueError:
                    delay = 60
                self._retry_at = time.monotonic() + max(60, delay)
            mime = (
                response.headers.get("content-type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            if (
                response.status_code != 200
                or mime not in accept.split(", ")
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                return None
            body = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline or len(body) + len(chunk) > limit:
                    return None
                body.extend(chunk)
        return bytes(body), mime
