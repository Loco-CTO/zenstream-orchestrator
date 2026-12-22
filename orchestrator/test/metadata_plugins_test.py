import os
import unittest
from unittest.mock import patch

from api.zenstream import library_routes as routes
from app.database import DatabaseHandler
from app.metadata_plugins import PLUGINS, generations
from app.providers import (
    LastFmClient,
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
        self.assertEqual(
            self.client.get(self.base + "providers").json()["tmdb"]["credential"],
            "legacy-secret",
        )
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

    def test_tvdb_pin_and_lastfm_backfill(self):
        self.authorize()
        path = self.base + "providers/"
        with (
            patch.object(TVDBClient, "test"),
            patch.object(LastFmClient, "test"),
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
            self.assertEqual(result.status_code, 200)
            self.assertNotIn("private-key", result.text)
            enqueue.assert_called_once()
        for provider in ("musicbrainz", "unknown"):
            self.assertEqual(
                self.client.put(path + provider, json={"clear": True}).status_code, 400
            )
