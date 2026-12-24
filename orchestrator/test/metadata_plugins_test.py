import os
import unittest
from unittest.mock import patch

import httpx
from api.zenstream import library_routes as routes
from app.database import DatabaseHandler
from app.metadata_plugins import PLUGINS, generations
from app.metadata_services import MetadataImageIngestService
from app.providers import (
    MetadataService,
    MusicBrainzClient,
    ProviderError,
    TMDBClient,
    TVDBClient,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient


class MetadataPluginsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SECRET_KEY="test-key"))
        self.enterContext(patch.dict(generations))
        db = DatabaseHandler("sqlite", {}, ":memory:")
        self.addCleanup(db.close)
        self.enterContext(patch("app.config.Config")).return_value.database = db
        db.execute(
            "CREATE TABLE metadata_settings(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT)"
        )
        db.execute(
            "CREATE TABLE metadata_credentials(provider TEXT PRIMARY KEY,ciphertext TEXT,credential_type TEXT,validated_at TEXT,updated_at TEXT)"
        )
        self.enterContext(patch.object(routes.credentials, "db", db))
        self.enterContext(
            patch("app.providers.MetadataCredentials", return_value=routes.credentials)
        )
        self.enterContext(patch("app.providers.MetadataCache"))
        app = FastAPI()
        app.include_router(routes.router)
        self.client = self.enterContext(TestClient(app))
        self.base = "/api/admin/metadata/"
        self.url = self.base + "providers/tmdb"

    def authorize(self):
        self.enterContext(
            patch.object(routes, "authenticate_admin_request", return_value="admin")
        )

    def test_catalog_requires_session_and_never_returns_keys(self):
        path = self.base + "plugins"
        self.assertIn(self.client.get(path).status_code, (401, 403))
        self.authorize()
        routes.credentials.set("tmdb", {"value": "legacy-secret"}, "v4")
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("legacy-secret", response.text)
        self.assertEqual(
            {item["id"] for item in response.json()["plugins"]}, set(PLUGINS)
        )
        self.assertNotIn("legacy-secret", self.client.get(self.base + "providers").text)
        service = MetadataService()
        self.assertEqual(service.client("tmdb").credential_type, "v4")
        self.assertIsInstance(service.client("musicbrainz"), MusicBrainzClient)
        with patch.object(TMDBClient, "test", autospec=True) as probe:
            self.assertTrue(
                self.client.post(self.url + "/test", json={"useStored": True}).json()[
                    "ok"
                ]
            )
            self.assertEqual(probe.call_args.args[0].credential_type, "v4")

    def test_rotation_failure_and_clear(self):
        self.authorize()
        service = MetadataService()
        path = self.url + "?redact=true"
        with patch.object(TMDBClient, "test") as probe:
            result = self.client.put(path, json={"credential": "first-secret"})
            self.assertEqual(result.status_code, 200)
            self.assertNotIn("first-secret", result.text)
            self.assertNotIn(
                "first-secret",
                routes.credentials.db.execute(
                    "SELECT ciphertext FROM metadata_credentials"
                )[0][0],
            )
            original = service.client("tmdb")
            probe.side_effect = ProviderError("second-secret")
            result = self.client.put(path, json={"credential": "second-secret"})
            self.assertEqual(result.status_code, 400)
            self.assertNotIn("second-secret", result.text)
            self.assertIs(original, service.client("tmdb"))
            self.assertEqual(routes.credentials.get("tmdb"), {"value": "first-secret"})
            probe.side_effect = None
            self.client.put(
                path, json={"apiKey": "replacement", "credentialType": "bearer"}
            )
            self.assertEqual(service.client("tmdb").credentials["value"], "replacement")
            self.assertFalse(
                self.client.put(path, json={"clear": True}).json()["configured"]
            )
            with self.assertRaises(ProviderError):
                service.client("tmdb")

    def test_tvdb_pin_and_lastfm_retirement(self):
        self.authorize()
        path = self.base + "providers/"
        with (
            patch.object(TVDBClient, "test"),
            patch.object(
                routes.scheduler, "enqueue_metadata_missing", return_value={}
            ) as enqueue,
        ):
            result = self.client.put(
                path + "tvdb?redact=true",
                json={"apiKey": "secret-key", "pin": "private-pin"},
            )
            self.assertEqual(result.status_code, 200)
            self.assertNotIn("private-pin", result.text)
            self.assertEqual(
                MetadataService().client("tvdb").credentials["pin"], "private-pin"
            )
            result = self.client.put(path + "lastfm", json={"apiKey": "private-key"})
            self.assertEqual(result.status_code, 400)
            self.assertNotIn("private-key", result.text)
            enqueue.assert_not_called()
        for provider in ("musicbrainz", "unknown"):
            self.assertEqual(
                self.client.put(path + provider, json={"clear": True}).status_code, 400
            )

    def test_disable_keeps_credentials_and_history(self):
        self.authorize()
        db = routes.credentials.db
        db.execute(
            "INSERT INTO metadata_credentials VALUES ('lastfm','historical','api_key',NULL,NULL)"
        )
        routes.credentials.set("tmdb", {"value": "existing"}, "v4")
        service = MetadataService()
        original = service.client("tmdb")
        self.assertEqual(
            self.client.put(self.url, json={"enabled": False}).status_code, 200
        )
        with self.assertRaises(ProviderError):
            service.client("tmdb")
        with patch.object(original, "_http_client") as client:
            with self.assertRaises(ProviderError):
                original._get("https://api.themoviedb.org/3/movie/123")
            client.return_value.get.assert_not_called()
        with patch("app.metadata_services.socket.getaddrinfo") as resolve:
            with self.assertRaisesRegex(ValueError, "Artwork provider disabled"):
                MetadataImageIngestService._validate_provider_url(
                    "https://image.tmdb.org/t/p/original/poster.jpg"
                )
            resolve.assert_not_called()
        self.assertEqual(
            self.client.post(self.url + "/test", json={"useStored": True}).status_code,
            400,
        )
        self.assertNotIn("lastfm", self.client.get(self.base + "providers").json())
        self.assertEqual(
            db.execute(
                "SELECT ciphertext FROM metadata_credentials WHERE provider='lastfm'"
            )[0][0],
            "historical",
        )
        self.assertEqual(
            self.client.put(self.url, json={"enabled": True}).status_code, 200
        )
        self.assertIsNot(service.client("tmdb"), original)
        self.assertEqual(routes.credentials.get("tmdb")["value"], "existing")

    def test_cover_art_disable_during_redirect_suppresses_the_second_request(self):
        self.authorize()
        client = MetadataService().client("musicbrainz")
        calls = []

        def archive(request):
            calls.append(str(request.url))
            self.assertEqual(
                self.client.put(
                    self.base + "providers/coverartarchive", json={"enabled": False}
                ).status_code,
                200,
            )
            return httpx.Response(
                307,
                headers={
                    "Location": "https://archive.org/download/mbid-example/index.json",
                },
            )

        with (
            httpx.Client(transport=httpx.MockTransport(archive)) as transport,
            patch.object(client, "_http_client", return_value=transport),
            self.assertRaises(ProviderError),
        ):
            client._get(
                "https://coverartarchive.org/release/example", follow_redirects=True
            )
        self.assertEqual(calls, ["https://coverartarchive.org/release/example"])
