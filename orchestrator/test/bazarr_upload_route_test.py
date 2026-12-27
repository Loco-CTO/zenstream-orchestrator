import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, patch

from api.zenstream import bazarr_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient


class SubtitleUploadRouteTest(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(bazarr_routes.router)
        self.client = TestClient(app, headers={"Origin": "http://testserver"})
        self.addCleanup(self.client.close)
        self.enterContext(
            patch.object(
                bazarr_routes,
                "_require_account",
                AsyncMock(return_value=({"id": "viewer"}, "session")),
            )
        )
        self.account = self.enterContext(patch.object(bazarr_routes, "Account"))
        self.submit = self.enterContext(
            patch.object(bazarr_routes, "_upload", return_value={"state": "processing"})
        )
        self.account.return_value.subtitle_permissions.return_value = {
            "allowSubtitleUploads": True,
            "allowSubtitleReplacement": False,
        }
        self.data = {
            "sourceId": "source",
            "language": "en",
            "forced": "false",
            "hi": "false",
        }
        self.file = {
            "file": (
                "fixture.srt",
                b"1\n00:00:01,000 --> 00:00:02,000\nHello\n",
                "application/x-subrip",
            )
        }

    def post(self, data=None, files=None):
        return self.client.post(
            "/api/catalog/items/item/bazarr/upload",
            data=self.data if data is None else data,
            files=self.file if files is None else files,
        )

    def test_denied_request_never_calls_bazarr(self):
        self.account.return_value.subtitle_permissions.return_value[
            "allowSubtitleUploads"
        ] = False
        with patch.object(bazarr_routes, "BazarrSubtitleService") as upstream:
            response = self.post()
        self.assertEqual(response.status_code, 403)
        upstream.assert_not_called()

    def test_upload_options_are_source_bound_permission_gated_and_not_cached(self):
        path = "/api/catalog/items/item/bazarr/upload/options?sourceId=selected"
        result = {"options": [{"language": "ja", "forced": True, "hi": False}]}
        with patch.object(
            bazarr_routes, "_upload_options", return_value=result
        ) as options:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), result)
            self.assertEqual(response.headers["cache-control"], "no-store")
            options.assert_called_once_with("viewer", "item", "selected")
            self.account.return_value.subtitle_permissions.return_value[
                "allowSubtitleUploads"
            ] = False
            self.assertEqual(self.client.get(path).status_code, 403)
            options.assert_called_once()

    def test_cross_site_cookie_request_is_rejected(self):
        response = self.client.post(
            "/api/catalog/items/item/bazarr/upload",
            data=self.data,
            files=self.file,
            headers={"Origin": "https://other.invalid"},
        )
        self.assertEqual(response.status_code, 403)

    def test_valid_upload_is_submitted_after_validation(self):
        response = self.post()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["state"], "processing")
        self.submit.assert_called_once()
        self.assertEqual(self.account.return_value.subtitle_permissions.call_count, 2)

    def test_permission_revocation_during_upload_is_observed(self):
        self.account.return_value.subtitle_permissions.side_effect = [
            {"allowSubtitleUploads": True},
            {"allowSubtitleUploads": False},
        ]
        self.assertEqual(self.post().status_code, 403)

    def test_malformed_file_and_fields_are_rejected(self):
        self.assertEqual(
            self.post(files={"file": ("bad.srt", b"not subtitles")}).status_code, 400
        )
        self.assertEqual(
            self.post(data=self.data | {"forced": "maybe"}).status_code, 400
        )
        self.assertEqual(
            self.post(data=self.data | {"replacement": "true"}).status_code, 400
        )

    def test_oversized_body_is_rejected_before_multipart_parsing(self):
        with patch.object(bazarr_routes, "read_subtitle_upload") as read:
            response = self.client.post(
                "/api/catalog/items/item/bazarr/upload",
                content=b"x" * (bazarr_routes._MAX_MULTIPART_BYTES + 1),
                headers={"content-type": "multipart/form-data; boundary=fixture"},
            )
        self.assertEqual(response.status_code, 413)
        read.assert_not_called()

    def test_concurrent_uploads_are_bounded(self):
        ready = threading.Barrier(5)
        release = threading.Event()
        original = bazarr_routes.read_subtitle_upload

        async def delayed(upload):
            ready.wait(timeout=10)
            await asyncio.to_thread(release.wait, 10)
            return await original(upload)

        with (
            patch.object(bazarr_routes, "read_subtitle_upload", delayed),
            ThreadPoolExecutor(max_workers=5) as pool,
        ):
            pending = [pool.submit(self.post) for _ in range(4)]
            try:
                ready.wait(timeout=10)
                self.assertEqual(
                    pool.submit(self.post).result(timeout=10).status_code, 429
                )
            finally:
                release.set()
            self.assertEqual(
                [future.result(timeout=10).status_code for future in pending],
                [202] * 4,
            )


if __name__ == "__main__":
    unittest.main()
