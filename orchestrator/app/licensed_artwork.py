"""Original-byte storage for explicitly authorized artist artwork."""

import hashlib
import os
import tempfile
from pathlib import Path

IMAGE_LIMIT = 2 * 1024 * 1024
MIME_SUFFIXES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
IMAGE_ACCEPT = ", ".join(MIME_SUFFIXES)


def cache_path(
    db_file: str | os.PathLike | None, provider: str, key: str
) -> Path | None:
    if not db_file or db_file == ":memory:":
        return None
    filename = hashlib.sha256(key.encode("ascii")).hexdigest()
    # A dedicated subdirectory retains original bytes and is not swept by the
    # projection's cleanup of unreferenced WebP files at the root.
    return Path(db_file).parent / "metadata-cache" / "images" / provider / filename


def accepted_image(content_type: str, body: bytes) -> bool:
    # Raster only; never serve SVG, remote markup, or bytes beyond our limit.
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


def read_image(
    target: Path | None, *, sha256: str | None = None
) -> tuple[bytes, str] | None:
    if target is None:
        return None
    for mime, suffix in MIME_SUFFIXES.items():
        path = target.with_suffix(f".{suffix}")
        try:
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as file:
                data = file.read(IMAGE_LIMIT + 1)
            if accepted_image(mime, data) and (
                sha256 is None or hashlib.sha256(data).hexdigest() == sha256
            ):
                return data, mime
        except OSError:
            continue
    return None


def write_image(target: Path, image: tuple[bytes, str]) -> bool:
    """Publish accepted original bytes atomically, without derivatives."""
    data, mime = image
    if not accepted_image(mime, data):
        return False
    path = target.with_suffix(f".{MIME_SUFFIXES[mime]}")
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        temporary.replace(path)
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
