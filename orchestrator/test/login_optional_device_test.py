import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream import client_routes
from app.database import DatabaseHandler
from app.models.account import Account
from app.models.playback_viewer import PlaybackViewerStore
from fastapi import FastAPI
from fastapi.testclient import TestClient


class LoginOptionalDeviceTest(unittest.TestCase):
    def test_login_without_device_links_and_reuses_legacy_device(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
            db_path = Path(directory) / "fixture.db"
            root = Path(__file__).resolve().parents[2]
            config = AlembicConfig(str(root / "alembic.ini"))
            config.set_main_option("script_location", str(root / "migrations"))
            config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
            command.upgrade(config, "head")
            database = DatabaseHandler("sqlite", {}, str(db_path))
            cleanup.callback(database.close)
            app = FastAPI()
            app.include_router(client_routes.router)
            credentials = {
                "username": "optional-device-fixture",
                "password": "fixture-password-123",
            }
            with (
                patch(
                    "app.models.account.Config",
                    return_value=SimpleNamespace(database=database),
                ),
                patch.object(client_routes, "publish_discord"),
                patch.object(
                    client_routes,
                    "PlaybackViewerStore",
                    return_value=PlaybackViewerStore(database),
                ),
                TestClient(app, raise_server_exceptions=False) as client,
            ):
                user = Account().create(**credentials)
                denied = client.post(
                    "/api/auth/login",
                    json={**credentials, "password": "wrong-fixture-password"},
                )
                self.assertEqual(denied.status_code, 401)
                self.assertEqual(
                    database.execute(
                        "SELECT COUNT(*) FROM user_sessions WHERE user_id=?",
                        (user["id"],),
                    ),
                    [(0,)],
                )

                legacy_device_id = None
                for options in ({}, {}, {"authFlow": "refresh-v1"}):
                    response = client.post(
                        "/api/auth/login", json={**credentials, **options}
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    login = response.json()
                    self.assertEqual(login["user"]["id"], user["id"])
                    self.assertTrue(login["token"])
                    self.assertEqual(bool(login.get("refreshToken")), bool(options))
                    who = client.get(
                        "/api/auth/me",
                        headers={"Authorization": f"Bearer {login['token']}"},
                    )
                    self.assertEqual(who.status_code, 200, who.text)
                    self.assertEqual(who.json()["user"]["id"], user["id"])
                    rows = self._linked_device(database, login["sessionId"], user["id"])
                    self.assertEqual(len(rows), 1)
                    identity, *device_values = rows[0]
                    self.assertEqual(
                        device_values, ["legacy", "unknown", None, None, None]
                    )
                    if legacy_device_id is not None:
                        self.assertEqual(identity, legacy_device_id)
                    legacy_device_id = identity
                self.assertEqual(
                    database.execute(
                        "SELECT COUNT(*) FROM user_devices WHERE user_id=? AND device_key='legacy'",
                        (user["id"],),
                    ),
                    [(1,)],
                )

                # A complete device stays separate and is updated in place as before.
                device = {
                    "deviceId": "fixture-android",
                    "deviceType": "android",
                    "deviceName": "Fixture device",
                    "clientName": "ZenStream Android",
                    "clientVersion": "1.0",
                }
                named_device_id = None
                for version in ("1.0", "1.1"):
                    response = client.post(
                        "/api/auth/login",
                        json={
                            **credentials,
                            "device": {**device, "clientVersion": version},
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    login = response.json()
                    rows = self._linked_device(database, login["sessionId"], user["id"])
                    self.assertEqual(len(rows), 1)
                    identity, *device_values = rows[0]
                    self.assertEqual(
                        device_values,
                        [
                            "fixture-android",
                            "android",
                            "Fixture device",
                            "ZenStream Android",
                            version,
                        ],
                    )
                    self.assertNotEqual(identity, legacy_device_id)
                    if named_device_id is not None:
                        self.assertEqual(identity, named_device_id)
                    named_device_id = identity

                desktop_key = "fixture-desktop"
                response = client.post(
                    "/api/auth/login",
                    json={
                        **credentials,
                        "device": {
                            "deviceId": desktop_key,
                            "deviceType": "browser",
                            "browser": "Chrome",
                            "deviceName": "Chrome on Windows",
                            "clientName": "ZenStream Web",
                        },
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                login = response.json()
                desktop_id = self._linked_device(
                    database, login["sessionId"], user["id"]
                )[0][0]
                report = {
                    "deviceId": desktop_key,
                    "clientName": "ZenStream Desktop",
                    "clientVersion": "1.13.0-rc.4",
                    "operatingSystem": "Windows",
                }
                self.assertEqual(
                    client.put("/api/auth/device", json=report).status_code, 401
                )
                response = client.put(
                    "/api/auth/device",
                    json=report,
                    headers={"Authorization": f"Bearer {login['token']}"},
                )
                self.assertEqual(response.status_code, 204, response.text)
                self.assertEqual(
                    self._linked_device(database, login["sessionId"], user["id"]),
                    [
                        (
                            desktop_id,
                            desktop_key,
                            "desktop",
                            "ZenStream Desktop",
                            "ZenStream Desktop",
                            "1.13.0-rc.4",
                        )
                    ],
                )

    @staticmethod
    def _linked_device(database, session_id, user_id):
        return database.execute(
            "SELECT d.id,d.device_key,d.device_type,d.device_name,d.client_name,d.client_version "
            "FROM user_sessions s JOIN user_devices d ON d.id=s.device_id "
            "WHERE s.id=? AND s.user_id=? AND d.user_id=s.user_id",
            (session_id, user_id),
        )
