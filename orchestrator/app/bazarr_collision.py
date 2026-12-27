"""Read-only filesystem checks for stock Bazarr upload destinations.

Filename derivation is deliberately limited and never authorizes an upload.
Callers must establish the complete set of possible stock output filenames.
"""

import os
import stat
from enum import Enum
from pathlib import Path


class CollisionResult(Enum):
    CLEAR = "clear"
    CONFLICT = "conflict"
    INDETERMINATE = "indeterminate"


def stock_filename_candidates(
    media_name,
    upload_name,
    language,
    *,
    forced,
    hi,
    single_language,
    original_format,
    postprocessing_enabled,
    automatic_sync_enabled,
    hi_extension=None,
):
    """Return known stock output names, or None when naming is uncertain.

    This deliberately supports only cases established by stock Bazarr source
    and the local stock fixture. Callers must independently validate the media
    mapping, uploaded content, permissions, profile and fresh settings. It does
    not account for pending operations or authorize an upload.
    """
    if not all(
        type(value) is bool
        for value in (
            forced,
            hi,
            single_language,
            original_format,
            postprocessing_enabled,
            automatic_sync_enabled,
        )
    ):
        return None
    # A command can write arbitrary paths; sync can also write a .synced file.
    if postprocessing_enabled or automatic_sync_enabled:
        return None
    if not all(isinstance(value, str) for value in (media_name, upload_name, language)):
        return None
    for name in (media_name, upload_name):
        if (
            not name
            or not name.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
            or any(char in name for char in ("/", "\\", ":"))
            or name in {".", ".."}
        ):
            return None
    media_stem, media_extension = os.path.splitext(media_name)
    if not media_stem or not media_extension:
        return None
    upload_extension = os.path.splitext(upload_name)[1]
    if upload_extension not in {".srt", ".ass", ".ssa"}:
        return None
    if original_format and upload_extension not in {".srt", ".ass"}:
        return None
    output_extension = upload_extension if original_format else ".srt"
    if single_language:
        return frozenset({media_stem + output_extension})
    # The stock custom language map makes some code2 values differ from their
    # filename tags. Only these plain, unregioned languages are established.
    if language not in {"en", "ja"}:
        return None
    tagged_stem = f"{media_stem}.{language}"
    # Forced takes precedence in stock Bazarr's filename calculation.
    if forced:
        return frozenset({f"{tagged_stem}.forced{output_extension}"})
    # Stock Bazarr sets its runtime HI suffix from general.hi_extension. The
    # upload processing can also remove or add HI, so check both destinations.
    if hi_extension not in ("hi", "sdh"):
        return None
    return frozenset(
        {
            tagged_stem + output_extension,
            f"{tagged_stem}.{hi_extension}{output_extension}",
        }
    )


def check_candidates(library_directory, relative_media_path, general, candidates):
    """Check verified candidate names in every supported possible destination.

    Stock Bazarr can fall back to the media directory if creation of its
    configured relative subtitle directory fails, so inspect both. Unknown
    settings, inaccessible files, escaping paths and an empty or malformed
    candidate set are indeterminate. A verified missing relative directory is
    empty at the time of the check; the fallback directory is still inspected.
    """
    try:
        if (
            not isinstance(general, dict)
            or not isinstance(candidates, (set, frozenset))
            or not candidates
        ):
            return CollisionResult.INDETERMINATE
        if any(
            not isinstance(name, str)
            or not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or "\x00" in name
            for name in candidates
        ):
            return CollisionResult.INDETERMINATE
        root = Path(library_directory).resolve(strict=True)
        relative = Path(relative_media_path)
        if not root.is_dir() or relative.is_absolute() or ".." in relative.parts:
            return CollisionResult.INDETERMINATE
        media = (root / relative).resolve(strict=True)
        if not media.is_relative_to(root) or not media.is_file():
            return CollisionResult.INDETERMINATE
        mode = general.get("subfolder")
        custom = general.get("subfolder_custom")
        if (
            "subfolder_custom" not in general
            or mode not in {"current", "relative"}
            or not isinstance(custom, (str, type(None)))
        ):
            return CollisionResult.INDETERMINATE
        custom = custom or ""
        directories = {media.parent}
        if mode == "relative" and custom.strip():
            subfolder = Path(custom.strip())
            if subfolder.is_absolute() or ".." in subfolder.parts:
                return CollisionResult.INDETERMINATE
            directory = media.parent
            for part in subfolder.parts:
                entry = directory / part
                try:
                    entry.lstat()
                except FileNotFoundError:
                    # Bazarr can create this path or fall back to the media
                    # directory. Its first missing component cannot contain a
                    # pre-existing subtitle at the time of this check.
                    break
                directory = entry.resolve(strict=True)
                if not directory.is_relative_to(root) or not directory.is_dir():
                    return CollisionResult.INDETERMINATE
            else:
                directories.add(directory)
        for directory in directories:
            before = directory.stat()
            if not stat.S_ISDIR(before.st_mode):
                return CollisionResult.INDETERMINATE
            for name in candidates:
                try:
                    # Ask the destination filesystem directly: case and Unicode
                    # matching rules vary by filesystem and directory.
                    (directory / name).lstat()
                except FileNotFoundError:
                    continue
                else:
                    return CollisionResult.CONFLICT
            after = directory.stat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                return CollisionResult.INDETERMINATE
        return CollisionResult.CLEAR
    except (OSError, ValueError, TypeError, RuntimeError):
        return CollisionResult.INDETERMINATE
