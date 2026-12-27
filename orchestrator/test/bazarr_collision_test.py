import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.bazarr_collision import (
    CollisionResult,
    check_candidates,
    stock_filename_candidates,
)


class BazarrCandidateTest(unittest.TestCase):
    def derive(self, **changes):
        arguments = {
            "media_name": "Example.Movie.mkv",
            "upload_name": "subtitle.srt",
            "language": "en",
            "forced": True,
            "hi": False,
            "single_language": False,
            "original_format": True,
            "postprocessing_enabled": False,
            "automatic_sync_enabled": False,
        }
        arguments.update(changes)
        return stock_filename_candidates(**arguments)

    def test_forced_standard_language_and_format(self):
        self.assertEqual(self.derive(), frozenset({"Example.Movie.en.forced.srt"}))
        self.assertEqual(
            self.derive(language="ja", hi=True, upload_name="subtitle.ass"),
            frozenset({"Example.Movie.ja.forced.ass"}),
        )
        self.assertEqual(
            self.derive(upload_name="subtitle.ass", original_format=False),
            frozenset({"Example.Movie.en.forced.srt"}),
        )

    def test_single_language_omits_language_and_variant(self):
        self.assertEqual(
            self.derive(language="pb", forced=False, hi=True, single_language=True),
            frozenset({"Example.Movie.srt"}),
        )
        self.assertEqual(
            self.derive(
                upload_name="subtitle.ssa", original_format=False, single_language=True
            ),
            frozenset({"Example.Movie.srt"}),
        )

    def test_regular_and_sdh_candidates_cover_bazarr_reclassification(self):
        self.assertEqual(
            self.derive(forced=False, hi_extension="hi"),
            frozenset({"Example.Movie.en.srt", "Example.Movie.en.hi.srt"}),
        )
        self.assertEqual(
            self.derive(forced=False, hi=True, hi_extension="sdh", language="ja"),
            frozenset({"Example.Movie.ja.srt", "Example.Movie.ja.sdh.srt"}),
        )

    def test_unknown_naming_fails_closed(self):
        for changes in (
            {"forced": False},
            {"forced": False, "hi_extension": "../unsupported"},
            {"language": "pb"},
            {"upload_name": "subtitle.ssa"},
            {"original_format": None},
            {"single_language": 1},
            {"postprocessing_enabled": True},
            {"automatic_sync_enabled": True},
            {"media_name": "../Example.mkv"},
            {"media_name": "日本語.mkv"},
            {"upload_name": "subtitle.SRT"},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(self.derive(**changes))


class BazarrCollisionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.media = self.root / "movie.mkv"
        self.media.write_bytes(b"media")
        self.settings = {"subfolder": "current", "subfolder_custom": ""}

    def check(self, candidates=None, settings=None, media="movie.mkv"):
        return check_candidates(
            self.root, media, settings or self.settings, candidates or {"movie.ja.srt"}
        )

    def test_different_language_does_not_conflict_with_verified_candidates(self):
        (self.root / "movie.en.srt").write_text("existing")
        self.assertEqual(self.check(), CollisionResult.CLEAR)
        (self.root / "movie.ja.srt").write_text("existing")
        self.assertEqual(self.check(), CollisionResult.CONFLICT)

    def test_derived_forced_name_allows_other_language_and_detects_same_name(self):
        candidates = stock_filename_candidates(
            "movie.mkv",
            "upload.srt",
            "ja",
            forced=True,
            hi=False,
            single_language=False,
            original_format=True,
            postprocessing_enabled=False,
            automatic_sync_enabled=False,
        )
        (self.root / "movie.en.forced.srt").write_text("existing")
        self.assertEqual(self.check(candidates=candidates), CollisionResult.CLEAR)
        (self.root / "movie.ja.forced.srt").write_text("existing")
        self.assertEqual(self.check(candidates=candidates), CollisionResult.CONFLICT)

    def test_case_matching_uses_actual_filesystem_semantics(self):
        (self.root / "movie.JA.srt").write_text("existing")
        expected = (
            CollisionResult.CONFLICT
            if (self.root / "movie.ja.srt").exists()
            else CollisionResult.CLEAR
        )
        self.assertEqual(self.check(), expected)

    def test_candidate_lookup_obeys_case_sensitive_or_insensitive_filesystem(self):
        original_lstat = Path.lstat
        for case_insensitive in (False, True):

            def lookup(path, *args, case_insensitive=case_insensitive, **kwargs):
                if path.name == "movie.ja.srt":
                    if case_insensitive:
                        return self.media.stat()
                    raise FileNotFoundError
                return original_lstat(path, *args, **kwargs)

            with (
                self.subTest(case_insensitive=case_insensitive),
                patch.object(Path, "lstat", lookup),
            ):
                self.assertEqual(
                    self.check(),
                    (
                        CollisionResult.CONFLICT
                        if case_insensitive
                        else CollisionResult.CLEAR
                    ),
                )

    def test_relative_folder_and_fallback_are_checked(self):
        folder = self.root / "subs"
        folder.mkdir()
        settings = {"subfolder": "relative", "subfolder_custom": "subs"}
        self.assertEqual(self.check(settings=settings), CollisionResult.CLEAR)
        (folder / "movie.ja.srt").write_text("existing")
        self.assertEqual(self.check(settings=settings), CollisionResult.CONFLICT)
        (folder / "movie.ja.srt").unlink()
        (self.root / "movie.ja.srt").write_text("fallback")
        self.assertEqual(self.check(settings=settings), CollisionResult.CONFLICT)

    def test_indeterminate_for_unknown_destination_or_bad_source(self):
        for settings in (
            {"subfolder": "absolute", "subfolder_custom": "/other"},
            {"subfolder": "relative", "subfolder_custom": "../escape"},
            {},
        ):
            with self.subTest(settings=settings):
                self.assertEqual(
                    check_candidates(
                        self.root, "movie.mkv", settings, {"movie.ja.srt"}
                    ),
                    CollisionResult.INDETERMINATE,
                )
        self.assertEqual(
            self.check(media="../movie.mkv"), CollisionResult.INDETERMINATE
        )
        self.assertEqual(self.check(media="missing.mkv"), CollisionResult.INDETERMINATE)
        self.assertEqual(
            check_candidates(self.root, "movie.mkv", self.settings, set()),
            CollisionResult.INDETERMINATE,
        )

    def test_candidate_read_failure_is_indeterminate(self):
        with patch.object(Path, "lstat", side_effect=PermissionError):
            self.assertEqual(self.check(), CollisionResult.INDETERMINATE)

    def test_missing_relative_folder_checks_fallback(self):
        settings = {"subfolder": "relative", "subfolder_custom": "missing/nested"}
        self.assertEqual(self.check(settings=settings), CollisionResult.CLEAR)
        (self.root / "movie.ja.srt").write_text("fallback")
        self.assertEqual(self.check(settings=settings), CollisionResult.CONFLICT)

    def test_relative_folder_metadata_error_is_indeterminate(self):
        settings = {"subfolder": "relative", "subfolder_custom": "subs"}
        with patch.object(Path, "lstat", side_effect=PermissionError):
            self.assertEqual(
                self.check(settings=settings), CollisionResult.INDETERMINATE
            )

    def test_relative_folder_symlink_cannot_escape_library(self):
        with tempfile.TemporaryDirectory() as outside:
            try:
                (self.root / "link").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("directory symlinks unavailable")
            settings = {"subfolder": "relative", "subfolder_custom": "link/nested"}
            self.assertEqual(
                self.check(settings=settings), CollisionResult.INDETERMINATE
            )


if __name__ == "__main__":
    unittest.main()
