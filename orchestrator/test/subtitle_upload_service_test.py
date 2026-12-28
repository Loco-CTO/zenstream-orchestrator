import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app import subtitle_upload_service as subject
from app.bazarr import BazarrClient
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
        self.client.languages.return_value = [
            {"code2": "ja", "name": "Japanese"},
            {"code2": "en", "name": "English"},
            {"code2": "zt", "name": "Chinese Traditional"},
        ]
        self.service._fresh_media_profile.return_value = {
            "items": [
                {"language": "ja", "forced": True, "hi": False},
                {"language": "zt", "forced": False, "hi": False},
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
                    {
                        "language": "en",
                        "languageTag": "en",
                        "languageName": "English",
                        "forced": False,
                        "hi": True,
                    },
                    {
                        "language": "ja",
                        "languageTag": "ja",
                        "languageName": "Japanese",
                        "forced": True,
                        "hi": False,
                    },
                    {
                        "language": "zt",
                        "languageTag": "zh-TW",
                        "languageName": "Chinese Traditional",
                        "forced": False,
                        "hi": False,
                    },
                ]
            },
        )
        self.service._fresh_matched_media.assert_called_once()
        self.client.close.assert_called_once()
        self.assertEqual(
            self.db.read_execute("SELECT * FROM subtitle_pending_writes", ()), []
        )

    def test_multilingual_upload_checks_the_regional_destination(self):
        self.settings["general"]["single_language"] = False
        self.settings["general"]["hi_extension"] = "sdh"
        self.service._fresh_media_profile.return_value["items"] = [
            {"language": "zt", "forced": False, "hi": False}
        ]
        (self.root / "movie.zh-TW.srt").write_text("existing", encoding="utf-8")
        with self.assertRaises(HTTPException) as error:
            subject.upload(
                "viewer",
                "item",
                "source",
                "zt",
                False,
                False,
                "input.srt",
                b"content",
                False,
            )
        self.assertEqual(error.exception.status_code, 403)
        self.client.upload_subtitle.assert_not_called()
        (self.root / "movie.zh-TW.srt").unlink()
        result = subject.upload(
            "viewer",
            "item",
            "source",
            "zt",
            False,
            False,
            "input.srt",
            b"content",
            False,
        )
        self.assertEqual(result["state"], "processing")
        self.client.upload_subtitle.assert_called_once()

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

    def test_sync_enabled_upload_waits_for_the_exact_followup_job(self):
        self.settings["subsync"]["use_subsync"] = True
        self.settings["general"]["single_language"] = False
        self.settings["general"]["hi_extension"] = "hi"
        self.assertEqual(self.upload()["state"], "processing")
        self.client.upload_subtitle.assert_called_once()
        metadata = json.loads(
            self.db.connection.execute(
                "SELECT metadata FROM subtitle_pending_writes"
            ).fetchone()[0]
        )
        self.assertTrue(metadata["syncEnabled"])
        sync_path = "/fixture/movie.en.srt"
        jobs = [
            {"job_name": metadata["jobName"], "status": "completed"},
            {"job_name": "Syncing " + sync_path, "status": "running"},
        ]
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 123.0}}
            if path == "/system/status"
            else {"data": jobs}
            if path == "/system/jobs"
            else self.settings
        )
        self.assertEqual(
            subject.upload_status("viewer", "item", "source")["state"], "processing"
        )
        jobs[1] = {"job_name": "Synced " + sync_path, "status": "completed"}
        with patch("app.library.runtime.request_reconcile"):
            self.assertEqual(
                subject.upload_status("viewer", "item", "source")["state"],
                "unconfirmed",
            )

    def test_sync_enabled_upload_sends_stock_bazarr_multipart(self):
        requests = []

        def accept(request):
            requests.append(request)
            return httpx.Response(204)

        client = BazarrClient(
            {
                "address": "bazarr.test",
                "port": 6767,
                "apiKey": "test-key",
                "baseUrl": "",
                "useSsl": False,
            }
        )
        client._http_client.close()
        client._http_client = httpx.Client(
            transport=httpx.MockTransport(accept), headers={"X-Api-Key": "test-key"}
        )
        self.addCleanup(client.close)
        self.client.upload_subtitle.side_effect = client.upload_subtitle
        self.settings["subsync"]["use_subsync"] = True
        self.assertEqual(self.upload()["state"], "processing")
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.url.path, "/api/movies/subtitles")
        self.assertEqual(request.headers["X-Api-Key"], "test-key")
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: "
            + request.headers["Content-Type"].encode()
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + request.read()
        )
        parts = {
            part.get_param("name", header="content-disposition"): part
            for part in message.iter_parts()
        }
        self.assertEqual(parts["radarrid"].get_payload(decode=True), b"5")
        self.assertEqual(parts["language"].get_payload(decode=True), b"en")
        self.assertEqual(parts["forced"].get_payload(decode=True), b"false")
        self.assertEqual(parts["hi"].get_payload(decode=True), b"false")
        self.assertEqual(parts["file"].get_payload(decode=True), b"content")
        self.assertTrue(parts["file"].get_filename().endswith(".srt"))

    def test_episode_client_sends_bazarr_series_and_episode_ids(self):
        requests = []
        client = BazarrClient(
            {
                "address": "bazarr.test",
                "port": 6767,
                "apiKey": "test-key",
                "baseUrl": "",
                "useSsl": False,
            }
        )
        client._http_client.close()
        client._http_client = httpx.Client(
            transport=httpx.MockTransport(
                lambda request: (requests.append(request), httpx.Response(204))[1]
            )
        )
        self.addCleanup(client.close)
        client.upload_subtitle(
            "episode",
            {"seriesId": 12, "episodeId": 34},
            "zt",
            True,
            True,
            "upload.srt",
            b"subtitle",
        )
        request = requests[0]
        self.assertEqual(request.url.path, "/api/episodes/subtitles")
        body = request.read()
        for field, value in (
            ("seriesid", "12"),
            ("episodeid", "34"),
            ("language", "zt"),
            ("forced", "true"),
            ("hi", "true"),
        ):
            self.assertIn((f'name="{field}"\r\n\r\n{value}').encode(), body)

    def test_sync_temporary_file_is_never_replaced(self):
        self.settings["subsync"]["use_subsync"] = True
        (self.root / "movie.synced.srt").write_text("other sync", encoding="utf-8")
        with self.assertRaises(HTTPException) as error:
            self.upload(replace=True)
        self.assertEqual(error.exception.status_code, 409)
        self.client.upload_subtitle.assert_not_called()

    def test_sync_job_for_another_path_does_not_release_the_reservation(self):
        self.settings["subsync"]["use_subsync"] = True
        self.upload()
        metadata = json.loads(
            self.db.connection.execute(
                "SELECT metadata FROM subtitle_pending_writes"
            ).fetchone()[0]
        )
        jobs = [
            {"job_name": metadata["jobName"], "status": "completed"},
            {"job_name": "Synced /other/movie.srt", "status": "completed"},
        ]
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 123.0}}
            if path == "/system/status"
            else {"data": jobs}
            if path == "/system/jobs"
            else self.settings
        )
        self.assertEqual(
            subject.upload_status("viewer", "item", "source")["state"], "uncertain"
        )

    def test_long_sync_remains_reserved_until_the_matching_job_finishes(self):
        self.settings["subsync"]["use_subsync"] = True
        self.upload()
        row = self.db.connection.execute(
            "SELECT metadata FROM subtitle_pending_writes"
        ).fetchone()
        metadata = json.loads(row[0])
        metadata["submittedAt"] = 100
        self.db.write(
            "UPDATE subtitle_pending_writes SET metadata=?", (json.dumps(metadata),)
        )
        pending = subject.SubtitlePendingWrites(self.db)
        self.assertEqual(pending.recover_expired(now=5000), [])
        jobs = [
            {"job_name": metadata["jobName"], "status": "completed"},
            {"job_name": "Syncing /fixture/movie.srt", "status": "running"},
        ]
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 123.0}}
            if path == "/system/status"
            else {"data": jobs}
            if path == "/system/jobs"
            else self.settings
        )
        self.assertEqual(
            subject.upload_status("viewer", "item", "source")["state"], "processing"
        )
        jobs[1] = {"job_name": "Synced /fixture/movie.srt", "status": "completed"}
        with patch("app.library.runtime.request_reconcile"):
            self.assertEqual(
                subject.upload_status("viewer", "item", "source")["state"],
                "unconfirmed",
            )

    def test_expired_sync_with_no_remaining_jobs_is_reconciled(self):
        self.settings["subsync"]["use_subsync"] = True
        self.upload()
        metadata = json.loads(
            self.db.connection.execute(
                "SELECT metadata FROM subtitle_pending_writes"
            ).fetchone()[0]
        )
        metadata["submittedAt"] = 100
        self.db.write(
            "UPDATE subtitle_pending_writes SET metadata=?", (json.dumps(metadata),)
        )
        self.client.request.side_effect = lambda method, path: (
            {"data": {"start_time": 123.0}}
            if path == "/system/status"
            else {"data": []}
            if path == "/system/jobs"
            else self.settings
        )
        with patch("app.library.runtime.request_reconcile"):
            self.assertEqual(
                subject.upload_status("viewer", "item", "source")["state"],
                "unconfirmed",
            )

    def test_postprocessing_and_sync_debug_are_reported_before_dispatch(self):
        self.settings["general"]["use_postprocessing"] = True
        with self.assertRaises(HTTPException) as error:
            self.upload()
        self.assertEqual(
            error.exception.detail["code"], "SUBTITLE_POSTPROCESSING_UNSAFE"
        )
        self.settings["general"]["use_postprocessing"] = False
        self.settings["subsync"].update(use_subsync=True, debug=True)
        with self.assertRaises(HTTPException) as error:
            self.upload()
        self.assertEqual(error.exception.detail["code"], "SUBTITLE_SYNC_DEBUG_UNSAFE")
        self.client.upload_subtitle.assert_not_called()

    def test_changed_settings_block_dispatch(self):
        changed = {**self.settings, "subsync": {"use_subsync": True}}
        self.client.request.side_effect = [
            self.settings,
            changed,
        ]
        with self.assertRaises(HTTPException) as error:
            self.upload()
        self.assertEqual(error.exception.status_code, 409)
        self.client.upload_subtitle.assert_not_called()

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
