"""Bounded, lightweight validation for manually uploaded text subtitles.

Validation only inspects decoded text. The original bytes are returned intact so
that the upstream service can receive the selected file without reserialization.
"""

import codecs
import re

MAX_SUBTITLE_BYTES = 10 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_SUPPORTED_EXTENSIONS = {"srt", "ass", "ssa"}
_SRT_TIMING = re.compile(
    r"(?m)^[ \t]*\d+:\d{2}:\d{2}[,.]\d{1,3}[ \t]*-->[ \t]*"
    r"\d+:\d{2}:\d{2}[,.]\d{1,3}(?:[ \t]+[^\r\n]*)?[ \t\r]*$"
)
_ASS_EVENTS = re.compile(r"(?im)^[ \t]*\[events\][ \t\r]*$")
_ASS_EVENT_LINE = re.compile(r"(?im)^[ \t]*(?:dialogue|comment)[ \t]*:")


class SubtitleUploadError(ValueError):
    """An uploaded file is unsupported, unsafe, or structurally invalid."""


def subtitle_filename(filename: str) -> tuple[str, str]:
    """Validate a single filename and return its safe name and extension."""
    if not isinstance(filename, str):
        raise SubtitleUploadError("A subtitle filename is required.")
    name = filename.strip()
    if (
        not name
        or len(name) > 255
        or any(char in name for char in ("/", "\\", ":"))
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
        or "." not in name
    ):
        raise SubtitleUploadError("The subtitle filename is invalid.")
    stem, extension = name.rsplit(".", 1)
    extension = extension.lower()
    if not stem.strip(" .") or extension not in _SUPPORTED_EXTENSIONS:
        raise SubtitleUploadError("The subtitle format is unsupported.")
    return name, extension


def _subtitle_texts(data: bytes):
    # Decoding is solely for structural checks; upload bytes stay unchanged.
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encodings = ("utf-32",)
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ("utf-16",)
    elif b"\x00" in data:
        # A valid UTF-16 file can omit its BOM and start with thousands of
        # non-ASCII characters. Try both byte orders and check the structure.
        sample = data[:4096]
        even_nuls = sample[::2].count(0)
        odd_nuls = sample[1::2].count(0)
        encodings = (
            ("utf-16-le", "utf-16-be")
            if odd_nuls >= even_nuls
            else ("utf-16-be", "utf-16-le")
        )
    else:
        encodings = ("utf-8-sig", "cp932", "euc_jp", "gb18030", "cp1252")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeError:
            continue
        if "\x00" not in text:
            yield text


def validate_subtitle_bytes(filename: str, data: bytes) -> tuple[str, bytes]:
    """Reject clearly invalid content without parsing or rewriting subtitle cues."""
    name, extension = subtitle_filename(filename)
    if not isinstance(data, bytes) or not data:
        raise SubtitleUploadError("The subtitle file is empty.")
    if len(data) > MAX_SUBTITLE_BYTES:
        raise SubtitleUploadError("The subtitle file is too large.")
    if data.startswith((b"MZ", b"\x7fELF", b"PK\x03\x04", b"Rar!\x1a\x07")):
        raise SubtitleUploadError("The file is not a text subtitle.")
    decoded = False
    for text in _subtitle_texts(data):
        decoded = True
        if extension == "srt":
            if _SRT_TIMING.search(text):
                return name, data
        else:
            events = _ASS_EVENTS.search(text)
            if events and _ASS_EVENT_LINE.search(text, events.end()):
                return name, data
    if not decoded:
        raise SubtitleUploadError("The subtitle encoding is invalid or unsupported.")
    raise SubtitleUploadError("The subtitle file has no recognizable subtitle events.")


async def read_subtitle_upload(upload) -> tuple[str, bytes]:
    """Read at most the limit plus one byte and close the upload on every path."""
    try:
        subtitle_filename(upload.filename)
        data = bytearray()
        while True:
            chunk = await upload.read(
                min(_READ_CHUNK_BYTES, MAX_SUBTITLE_BYTES + 1 - len(data))
            )
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_SUBTITLE_BYTES:
                raise SubtitleUploadError("The subtitle file is too large.")
        return validate_subtitle_bytes(upload.filename, bytes(data))
    finally:
        await upload.close()
