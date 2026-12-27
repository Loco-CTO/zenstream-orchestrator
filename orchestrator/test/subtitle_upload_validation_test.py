import asyncio
import unittest
from io import BytesIO

from app.subtitle_upload_validation import (
    MAX_SUBTITLE_BYTES,
    SubtitleUploadError,
    read_subtitle_upload,
    subtitle_filename,
    validate_subtitle_bytes,
)

SRT = b"1\n00:00:01,000 --> 00:00:03,200\nHello\n"
ASS = (
    b"[Script Info]\nTitle: complex\n[V4+ Styles]\nStyle: Default,Arial,20\n"
    b"[Events]\nFormat: Layer, Start, End, Style, Text\n"
    b"Dialogue: 0,0:00:01.00,0:00:02.00,Default,{\\pos(10,20)\\k12}"
    + "字幕".encode("cp932")
    + b"\n"
)


class SubtitleValidationTest(unittest.TestCase):
    def test_preserves_multilingual_and_complex_content(self):
        for name, data in (
            ("test.srt", SRT),
            ("complex.ASS", ASS),
            ("complex.ssa", ASS),
        ):
            with self.subTest(name=name):
                actual_name, actual_data = validate_subtitle_bytes(name, data)
                self.assertEqual(name, actual_name)
                self.assertIs(actual_data, data)

    def test_utf16_unicode_srt_is_accepted_without_rewriting(self):
        data = SRT.decode().replace("Hello", "日本語").encode("utf-16")
        self.assertIs(validate_subtitle_bytes("字幕.srt", data)[1], data)

    def test_utf16_without_bom_is_accepted(self):
        for encoding in ("utf-16-le", "utf-16-be"):
            data = SRT.decode().encode(encoding)
            with self.subTest(encoding=encoding):
                self.assertIs(validate_subtitle_bytes("test.srt", data)[1], data)

    def test_large_invalid_multiline_text_is_rejected(self):
        with self.assertRaises(SubtitleUploadError):
            validate_subtitle_bytes("empty.srt", b"\n" * 200_000)

    def test_utf16_without_bom_with_long_multilingual_prefix(self):
        text = ";" + "字" * 3000 + "\n[Events]\nDialogue: 0,0,0,Default,字幕\n"
        for encoding in ("utf-16-le", "utf-16-be"):
            data = text.encode(encoding)
            with self.subTest(encoding=encoding):
                self.assertIs(validate_subtitle_bytes("test.ass", data)[1], data)

    def test_rejects_unsafe_or_unsupported_names(self):
        for name in (
            "../test.srt",
            "..\\test.srt",
            "C:test.srt",
            "test.zip",
            ".srt",
            "bad\x00.srt",
        ):
            with self.subTest(name=name), self.assertRaises(SubtitleUploadError):
                subtitle_filename(name)

    def test_rejects_empty_invalid_and_binary_files(self):
        for name, data in (
            ("x.srt", b""),
            ("x.srt", b"ordinary text"),
            ("x.ass", b"[Events]\nFormat: Text\n"),
            ("x.ass", b"Dialogue: outside section\n[Events]\n"),
            ("x.srt", b"PK\x03\x04" + SRT),
            ("x.srt", b"MZ" + SRT),
        ):
            with self.subTest(name=name), self.assertRaises(SubtitleUploadError):
                validate_subtitle_bytes(name, data)


class FakeUpload:
    def __init__(self, data, filename="test.srt", error=None):
        self.filename = filename
        self.stream = BytesIO(data)
        self.closed = False
        self.error = error
        self.total_read = 0

    async def read(self, amount):
        if self.error:
            raise self.error
        chunk = self.stream.read(amount)
        self.total_read += len(chunk)
        return chunk

    async def close(self):
        self.closed = True
        self.stream.close()


class SubtitleUploadReadTest(unittest.IsolatedAsyncioTestCase):
    async def test_valid_upload_is_closed_and_bytes_are_preserved(self):
        upload = FakeUpload(ASS, "subtitle.ass")
        name, data = await read_subtitle_upload(upload)
        self.assertEqual("subtitle.ass", name)
        self.assertEqual(ASS, data)
        self.assertTrue(upload.closed)

    async def test_at_limit_accepted_and_over_limit_stops_after_one_extra_byte(self):
        exact = SRT + b"a" * (MAX_SUBTITLE_BYTES - len(SRT))
        accepted = FakeUpload(exact)
        self.assertEqual(exact, (await read_subtitle_upload(accepted))[1])
        oversized = FakeUpload(exact + b"xx")
        with self.assertRaises(SubtitleUploadError):
            await read_subtitle_upload(oversized)
        self.assertEqual(MAX_SUBTITLE_BYTES + 1, oversized.total_read)
        self.assertTrue(oversized.closed)

    async def test_close_on_invalid_filename_and_cancellation(self):
        invalid = FakeUpload(SRT, "../bad.srt")
        with self.assertRaises(SubtitleUploadError):
            await read_subtitle_upload(invalid)
        self.assertTrue(invalid.closed)
        cancelled = FakeUpload(SRT, error=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await read_subtitle_upload(cancelled)
        self.assertTrue(cancelled.closed)
