import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import subtitle_upload_service as subject
from fastapi import HTTPException


class TemporaryDatabase:
    def __init__(self, path):
        self.connection = sqlite3.connect(path)
        self.connection.execute(
            "CREATE TABLE subtitle_pending_writes (destination TEXT PRIMARY KEY, operation_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, created_at INTEGER NOT NULL, metadata TEXT NOT NULL DEFAULT '{}')"
        )
        self.connection.execute(
            "CREATE TABLE subtitle_write_history (operation_id TEXT PRIMARY KEY, entity_id TEXT NOT NULL, source_id TEXT NOT NULL, outcome TEXT NOT NULL, finished_at INTEGER NOT NULL)"
        )

    @contextmanager
    def transaction(self):
        with self.connection:
            yield self.connection.cursor()

    def write(self, query, parameters):
        with self.connection:
            self.connection.execute(query, parameters)

    def read_execute(self, query, parameters):
        return self.connection.execute(query, parameters).fetchall()


class SubtitleUploadServiceTest(unittest.TestCase):
    def test_upload_options_match_the_profile_and_do_not_reserve_a_write(self):
        self.service._fresh_media_profile.return_value = {
            "items": [
                {"language": "ja", "forced": True, "hi": False},
                {"language": "ja", "forced": True, "hi": False},
                {"language": "en", "forced": False, "hi": True},
                {"language": "fr", "hi": False},
                {"language": "eng", "forced": False, "hi": False},
            ],
        }
        self.assertEqual(
            subject.upload_options("viewer", "item", "selected"),
            {
                "options": [
                    {"language": "en", "forced": False, "hi": True},
                    {"language": "ja", "forced": True, "hi": False},
                ]
            },
        )
        self.service._fresh_matched_media.assert_called_once()
        self.client.close.assert_called_once()
        self.assertEqual(
            self.db.read_execute("SELECT * FROM subtitle_pending_writes", ()), []
        )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "movie.mkv").write_bytes(b"media")
        self.db = TemporaryDatabase(self.root / "test.sqlite")
        self.addCleanup(self.db.connection.close)
        self.target = SimpleNamespace(
            library_directory=str(self.root),
            relative_path="movie.mkv",
            media_file_id="media",
            media_type="movie",
            library_id="library",
            size=1,
            modified_ns=2,
            quick_fingerprint="fingerprint",
            bazarr_root_path="/fixture",
            target_path="/fixture/movie.mkv",
        )
        self.enterContext(patch.object(subject, "_target", return_value=self.target))
        self.enterContext(
            patch.object(subject, "_find_mapped_target", return_value={"movieId": 5})
        )
        self.enterContext(
            patch.object(
                subject, "Config", return_value=SimpleNamespace(database=self.db)
            )
        )
        self.account = self.enterContext(patch.object(subject, "Account"))
        self.account.return_value.subtitle_permissions.return_value = {
            "allowSubtitleUploads": True,
            "allowSubtitleReplacement": False,
        }
        self.service = self.enterContext(
            patch.object(subject, "BazarrSubtitleService")
        ).return_value
        self.client = self.service._client.return_value
        self.service._fresh_media_profile.return_value = {
            "originalFormat": 0,
            "items": [{"language": "en", "forced": False, "hi": False}],
        }
        self.settings = {
            "general": {
                "single_language": True,
                "use_postprocessing": False,
                "use_m49_language_tag": False,
                "subfolder": "current",
                "subfolder_custom": "",
            },
            "subsync": {"use_subsync": False},
        }
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 123.0}}
            if path == "/system/status"
            else self.settings
        )

    def upload(self, replace=False):
        return subject.upload(
            "viewer",
            "item",
            "source",
            "en",
            False,
            False,
            "input.srt",
            b"content",
            replace,
        )

    def test_permission_denial_never_dispatches_and_releases_reservation(self):
        self.account.return_value.subtitle_permissions.return_value[
            "allowSubtitleUploads"
        ] = False
        with self.assertRaises(HTTPException) as error:
            self.upload()
        self.assertEqual(error.exception.status_code, 403)
        self.client.upload_subtitle.assert_not_called()
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM subtitle_pending_writes"
            ).fetchone()[0],
            0,
        )

    def test_collision_requires_both_grant_and_confirmation(self):
        (self.root / "movie.srt").write_text("existing")
        with self.assertRaises(HTTPException) as error:
            self.upload(replace=True)
        self.assertEqual(error.exception.status_code, 403)
        self.client.upload_subtitle.assert_not_called()

    def test_replacement_requires_explicit_confirmation_even_with_grant(self):
        (self.root / "movie.srt").write_text("existing")
        self.account.return_value.subtitle_permissions.return_value[
            "allowSubtitleReplacement"
        ] = True
        with self.assertRaises(HTTPException) as error:
            self.upload(replace=False)
        self.assertEqual(error.exception.status_code, 409)
        self.client.upload_subtitle.assert_not_called()
        self.assertEqual(self.upload(replace=True)["state"], "processing")

    def test_late_permission_revocation_blocks_dispatch(self):
        self.account.return_value.subtitle_permissions.side_effect = [
            {"allowSubtitleUploads": True, "allowSubtitleReplacement": False},
            {"allowSubtitleUploads": False, "allowSubtitleReplacement": False},
        ]
        with self.assertRaises(HTTPException) as error:
            self.upload()
        self.assertEqual(error.exception.status_code, 403)
        self.client.upload_subtitle.assert_not_called()

    def test_accepted_upload_remains_processing_and_blocks_other_writes(self):
        result = self.upload()
        self.assertEqual(result["state"], "processing")
        self.client.upload_subtitle.assert_called_once()
        with self.assertRaises(HTTPException) as error:
            self.upload()
        self.assertEqual(error.exception.status_code, 409)

    def test_bazarr_restart_and_missing_job_remain_uncertain(self):
        self.upload()
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 456.0}}
            if path == "/system/status"
            else {"data": []}
        )
        self.assertEqual(
            subject.upload_status("viewer", "item", "source")["state"], "uncertain"
        )
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM subtitle_pending_writes"
            ).fetchone()[0],
            1,
        )
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 123.0}}
            if path == "/system/status"
            else {"data": []}
        )
        self.assertEqual(
            subject.upload_status("viewer", "item", "source")["state"], "uncertain"
        )
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM subtitle_pending_writes"
            ).fetchone()[0],
            1,
        )

    def test_timeout_is_uncertain_and_does_not_release(self):
        self.client.upload_subtitle.side_effect = subject.BazarrError("timeout")
        self.assertEqual(self.upload()["state"], "uncertain")
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM subtitle_pending_writes"
            ).fetchone()[0],
            1,
        )

    def test_terminal_job_is_unconfirmed_not_success(self):
        self.upload()
        metadata = json.loads(
            self.db.connection.execute(
                "SELECT metadata FROM subtitle_pending_writes"
            ).fetchone()[0]
        )
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 123.0}}
            if path == "/system/status"
            else {"data": [{"job_name": metadata["jobName"], "status": "completed"}]}
            if path == "/system/jobs"
            else self.settings
        )
        with patch("app.library.runtime.request_reconcile") as reconcile:
            result = subject.upload_status("viewer", "item", "source")
        self.assertEqual(result["state"], "unconfirmed")
        self.assertEqual(
            subject.upload_status("viewer", "item", "source")["state"], "unconfirmed"
        )
        reconcile.assert_called_once()

    def test_ambiguous_provider_jobs_remain_uncertain(self):
        self.db.connection.execute(
            "INSERT INTO subtitle_pending_writes VALUES (?, ?, ?, ?, ?, ?)",
            (
                subject.subtitle_destination(self.target),
                "operation",
                "download",
                "submitted",
                int(time.time()),
                json.dumps(
                    {
                        "sourceId": "source",
                        "entityId": "item",
                        "startTime": "123.0",
                        "jobIds": [],
                        "submittedAt": int(time.time()),
                    }
                ),
            ),
        )
        self.db.connection.commit()
        jobs = [
            {
                "job_id": i,
                "job_name": "Manually downloading Subtitles",
                "status": "completed",
            }
            for i in (1, 2)
        ]
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 123.0}}
            if path == "/system/status"
            else {"data": jobs}
        )
        self.assertEqual(
            subject.upload_status("viewer", "item", "source")["state"], "uncertain"
        )
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM subtitle_pending_writes"
            ).fetchone()[0],
            1,
        )

    def test_one_external_terminal_job_does_not_release_provider_reservation(self):
        submitted_at = int(time.time())
        self.db.connection.execute(
            "INSERT INTO subtitle_pending_writes VALUES (?, ?, ?, ?, ?, ?)",
            (
                subject.subtitle_destination(self.target),
                "operation",
                "download",
                "submitted",
                submitted_at,
                json.dumps(
                    {
                        "sourceId": "source",
                        "entityId": "item",
                        "startTime": "123.0",
                        "jobIds": [],
                        "submittedAt": submitted_at,
                    }
                ),
            ),
        )
        self.db.connection.commit()
        self.assertEqual(
            subject.upload_status("viewer", "item", "source")["state"], "uncertain"
        )
        self.client.request.assert_not_called()
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM subtitle_pending_writes"
            ).fetchone()[0],
            1,
        )

    def test_expired_uncertain_provider_download_reconciles_and_allows_retry(self):
        submitted_at = 100
        destination = subject.subtitle_destination(self.target)
        self.db.connection.execute(
            "INSERT INTO subtitle_pending_writes VALUES (?, ?, ?, ?, ?, ?)",
            (
                destination,
                "expired-operation",
                "download",
                "submitted",
                submitted_at,
                json.dumps(
                    {
                        "sourceId": "source",
                        "entityId": "item",
                        "submittedAt": submitted_at,
                    }
                ),
            ),
        )
        self.db.connection.commit()
        with (
            patch("app.subtitle_pending.time.time", return_value=1000),
            patch("app.library.runtime.request_reconcile") as reconcile,
        ):
            result = subject.upload_status("viewer", "item", "source")
        self.assertEqual(result["state"], "unconfirmed")
        self.assertEqual(
            self.db.connection.execute(
                "SELECT COUNT(*) FROM subtitle_pending_writes"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.db.connection.execute(
                "SELECT outcome FROM subtitle_write_history WHERE operation_id=?",
                ("expired-operation",),
            ).fetchone()[0],
            "unconfirmed",
        )
        reconcile.assert_called_once()
        replacement = subject.SubtitlePendingWrites(subject.Config().database).reserve(
            destination, "download"
        )
        self.assertNotEqual(replacement, "expired-operation")
