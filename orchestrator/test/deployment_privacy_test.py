import unittest
from unittest.mock import patch

from app.app import app
from fastapi.testclient import TestClient


class DeploymentPrivacyTest(unittest.TestCase):
    def assert_policy(self, response):
        self.assertEqual(
            response.headers.get_list("x-robots-tag"),
            ["noindex, nofollow, noarchive, nosnippet, noimageindex"],
        )
        self.assertEqual(response.headers.get_list("referrer-policy"), ["no-referrer"])

    def setUp(self):
        self.client = TestClient(
            app, follow_redirects=False, raise_server_exceptions=False
        )
        self.addCleanup(self.client.close)

    def test_policy_is_global(self):
        for path, status in (
            ("/", 200),
            ("/api/openapi.json", 200),
            ("/api/swagger/", 200),
            ("/api/redoc/", 200),
            ("/api/docs/", 307),
            ("/api/auth/me", 401),
            ("/api/playback/items/missing/stream", 401),
            ("/api/catalog/items/missing/images/poster?language=en", 401),
            ("/api/catalog/items/missing/images/poster", 422),
            ("/api/offline/assets/missing/content", 401),
            ("/robots.txt", 404),
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, status)
                self.assert_policy(response)

    def test_browser_preflight_keeps_cors_headers(self):
        origin = "http://localhost:3000"
        response = self.client.options(
            "/api/auth/browser-login",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["access-control-allow-origin"], origin)
        self.assertEqual(response.headers["access-control-allow-credentials"], "true")
        self.assert_policy(response)

    def test_unhandled_error_gets_policy(self):
        with patch("app.app.run_auth", side_effect=RuntimeError("test failure")):
            response = self.client.get("/", headers={"Authorization": "Bearer test"})
        self.assertEqual(response.status_code, 500)
        self.assert_policy(response)
