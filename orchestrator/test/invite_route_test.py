import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream.application_routes import router
from app.config import Config
from app.database import DatabaseHandler
from app.models.account import Account
from fastapi import FastAPI
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "http://127.0.0.1:19094"


class InviteRouteTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        database = Path(temp.name, "invites.db")
        migration = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
        migration.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        migration.set_main_option("sqlalchemy.url", f"sqlite:///{database.as_posix()}")
        command.upgrade(migration, "head")
        self.db = DatabaseHandler("sqlite", {}, str(database))
        self.addCleanup(self.db.close)
        self.enterContext(patch.object(Config(), "_database", self.db))
        account = Account(self.db).create("owner", "password123")
        self.db.execute("UPDATE users SET role='root' WHERE id=?", (account["id"],))
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.addCleanup(self.client.close)
        response = self.client.post(
            "/api/admin/login",
            json={"username": "owner", "password": "password123"},
            headers={"X-ZenStream-Auth-Flow": "refresh-v1"},
        )
        self.assertEqual(response.status_code, 202, response.text)

    def test_revoke_retains_history_and_rejects_registration(self):
        response = self.client.post(
            "/api/admin/invites",
            json={"libraryIds": [], "maxUses": None, "expiresInSeconds": None},
        )
        self.assertEqual(response.status_code, 201, response.text)
        invite = response.json()
        token = invite["token"]
        self.assertEqual(
            self.client.get(
                "/api/user/check_invite", params={"invite": token}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(f"/api/admin/invites/{invite['inviteId']}").status_code,
            204,
        )
        response = self.client.get("/api/admin/invites")
        self.assertEqual(response.status_code, 200, response.text)
        history = response.json()["invites"]
        self.assertEqual(history[0]["status"], "revoked")
        self.assertIsNotNone(history[0]["revokedAt"])
        self.assertNotIn(token, response.text)
        self.assertEqual(
            self.client.get(
                "/api/user/check_invite", params={"invite": token}
            ).status_code,
            403,
        )
        response = self.client.post(
            "/api/user/register",
            json={"invite": token, "username": "alice", "password": "password123"},
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM users WHERE username='alice'"), [(0,)]
        )
