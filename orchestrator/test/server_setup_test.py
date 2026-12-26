"""Real migration, administrator cookies and crash recovery for first-run setup."""

import contextlib
import hashlib
import io
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from alembic import command
from api.zenstream import application_routes, client_routes
from app import server_settings, setup
from app.config import Config, load_config
from app.models.admin import Admin
from fastapi import FastAPI
from fastapi.testclient import TestClient


class ServerSetupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = (
            Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "base.db"
        )
        with Config._lock:
            command.upgrade(Config._alembic(cls.base), "0077_server_settings")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "orchestrator.db"
        self.code = self.root / ".zenstream-setup-code"
        self.enterContext(
            patch.dict(
                os.environ, METADATA_PATH=str(self.root), SECRET_KEY="test-secret"
            )
        )
        os.environ.pop("ZENSTREAM_EXPECTED_INSTANCE_ID", None)
        self.enterContext(patch.object(Config, "_instance", None))
        self.enterContext(patch.object(server_settings, "_active", {}))
        self.enterContext(patch.dict(client_routes._RATE_LIMIT_EVENTS, clear=True))
        self.addCleanup(self.close)
        api = FastAPI()
        api.include_router(application_routes.router)
        self.client = self.enterContext(
            TestClient(
                api,
                base_url="https://server.test",
                headers={"Origin": "https://server.test"},
            )
        )

    def close(self):
        if Config._instance and hasattr(Config._instance, "instance_id"):
            Config._instance.database.close()
        Config._instance = None

    def start(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            db = load_config().database
        self.assertNotIn("Password:", output.getvalue())
        if self.code.exists():
            self.assertNotIn(self.code.read_text(), output.getvalue())
        return db

    def fresh(self):
        # Alembic's module context is shared with deferred startup on worker threads.
        with Config._lock:
            self.path.write_bytes(self.base.read_bytes())
            cfg = Config._alembic(self.path)
            cfg.attributes["fresh_installation"] = True
            command.upgrade(cfg, "head")
            return self.start()

    def payload(self):
        return {
            "code": self.code.read_text(),
            "username": "first.admin",
            "password": "example-password-123",
        }

    def operator(self, db):
        db.execute(
            "INSERT INTO users(id,username,password,password_scheme,role) "
            "VALUES('fixture-operator','operator',?,'argon2id','admin')",
            (Admin.hash_password("fixture-operator-password"),),
        )
        response = self.client.post(
            "/api/admin/login",
            json={"username": "operator", "password": "fixture-operator-password"},
        )
        self.assertEqual(response.status_code, 202, response.text)

    def test_admin_export_and_legacy_routes(self):
        with patch.object(application_routes, "web_root", self.root):
            for route in ("admin", "admin/settings", "web/dashboard", "web/login"):
                folder = self.root / route
                folder.mkdir(parents=True)
                (folder / "index.html").write_text(route)
                expected = "admin" if route == "web/dashboard" else route
                self.assertEqual(self.client.get(f"/{route}/").text, expected)
                self.assertEqual(self.client.head(f"/{route}/").status_code, 200)
            response = self.client.get("/web/dashboard/?id=123", follow_redirects=False)
            self.assertEqual(response.headers["location"], "/admin/?id=123")
            for segment in ("--legacy-2", "---", "日本語"):
                folder = self.root / "admin" / segment
                folder.mkdir()
                (folder / "index.html").write_text(segment, encoding="utf-8")
                response = self.client.get(
                    f"/web/dashboard/{segment}/?id=123", follow_redirects=False
                )
                if segment == "--legacy-2":
                    self.assertEqual(response.status_code, 307)
                    self.assertEqual(
                        response.headers["location"], "/admin/--legacy-2/?id=123"
                    )
                else:
                    self.assertNotIn("location", response.headers)
            self.assertEqual(self.client.get("/admin").text, "admin")
            self.assertEqual(self.client.get("/admin/unknown/").status_code, 404)
            (self.root / "private.txt").write_text("private")
            self.assertEqual(
                self.client.get("/admin/%2e%2e/private.txt").status_code, 404
            )
            for path in ("/admin/setup", "/admin/setup/"):
                response = self.client.get(path, follow_redirects=False)
                self.assertEqual(response.headers["location"], "/web/setup/")

    def test_management_requires_administrator_credentials(self):
        self.start()
        for path in (
            "settings",
            "profile",
            "devices",
            "overview",
            "storage",
            "downloads",
            "setup",
        ):
            with self.subTest(path=path):
                self.assertIn(
                    self.client.get("/api/admin/" + path).status_code, (401, 403)
                )
        for method, path in (("patch", "settings"), ("post", "settings/validate")):
            response = self.client.request(
                method,
                "/api/admin/" + path,
                json={"revision": 0, "settings": {"playbackIdleSeconds": 99}},
            )
            self.assertIn(response.status_code, (401, 403))

    def test_claim_resume_and_complete(self):
        db = self.start()
        self.assertFalse(db.execute("SELECT username FROM users"))
        data = self.payload()
        self.assertEqual(
            self.client.get("/api/setup/status").json(),
            {"state": "unclaimed", "setupRequired": True, "claimRequired": True},
        )
        self.assertEqual(self.client.get("/api/admin/setup").status_code, 401)
        result = self.client.post("/api/setup/claim", json=data)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIn("HttpOnly", result.headers["set-cookie"])
        self.assertIn("Secure", result.headers["set-cookie"])
        self.assertIn("SameSite=strict", result.headers["set-cookie"])
        self.assertFalse(self.code.exists())
        self.assertEqual(
            db.execute("SELECT code_hash,expires_at FROM server_setup"), [(None, None)]
        )
        self.assertEqual(
            self.client.post("/api/setup/claim", json=data).status_code, 409
        )
        self.assertEqual(self.client.post("/api/admin/setup/complete").status_code, 409)
        db.execute(
            "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) VALUES('l','Films','movies','/media','now','now')"
        )
        self.assertEqual(
            self.client.patch("/api/admin/setup", json={"step": "review"}).status_code,
            200,
        )
        self.close()
        self.start()
        self.assertEqual(
            self.client.get("/api/admin/setup").json(),
            {"state": "configuring", "step": "review", "library": "Films"},
        )
        for _ in range(2):
            self.assertEqual(
                self.client.post("/api/admin/setup/complete").json()["state"], "ready"
            )
        self.assertEqual(
            self.client.patch("/api/admin/setup", json={"step": "library"}).status_code,
            409,
        )
        self.close()
        self.start()
        self.assertFalse(self.code.exists())
        self.assertFalse(self.client.get("/api/setup/status").json()["setupRequired"])
        self.assertEqual(
            self.client.get("/api/admin/profile").json()["username"], "first.admin"
        )

    def test_upgrade_preserves_password_and_reauthenticates_administrator(self):
        self.path.write_bytes(self.base.read_bytes())
        hashed = Admin.hash_password("old password")
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("INSERT INTO admins VALUES('owner',?,1,0,'argon2id')", (hashed,))
            db.execute(
                "INSERT INTO admin_sessions VALUES('owner',?,'2099-01-01')",
                (hashlib.sha256(b"original-session").hexdigest(),),
            )
            db.commit()
        db = self.start()
        self.assertEqual(setup.status(db)["state"], "ready")
        self.assertFalse(self.code.exists())
        self.assertEqual(
            db.execute("SELECT password FROM users WHERE role='root'"), [(hashed,)]
        )
        self.client.cookies.set("__Host-zenstream-admin", "original-session")
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 401)
        response = self.client.post(
            "/api/admin/login",
            json={"username": "owner", "password": "old password"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(
            self.client.get("/api/admin/profile").json()["username"], "owner"
        )
        self.assertEqual(
            self.client.post(
                "/api/admin/login",
                headers={"Username": "owner", "Password": "old password"},
            ).status_code,
            202,
        )
        self.assertIsNotNone(self.client.cookies.get("__Host-zenstream-session"))
        self.assertEqual(
            self.client.post(
                "/api/setup/claim",
                json={
                    "code": "wrong",
                    "username": "other",
                    "password": "example-password",
                },
            ).status_code,
            409,
        )

    def test_expiry_restart_and_rate_limit(self):
        db = self.fresh()
        data = self.payload()
        self.close()
        db = self.start()
        self.assertEqual(self.payload(), data)
        db.execute("UPDATE server_setup SET expires_at=0")
        self.assertEqual(
            self.client.post("/api/setup/claim", json=data).status_code, 403
        )
        self.close()
        db = self.start()
        self.assertNotEqual(self.payload(), data)
        for _ in range(7):
            self.assertEqual(
                self.client.post("/api/setup/claim", json=data).status_code, 403
            )
        self.assertEqual(
            self.client.post("/api/setup/claim", json=data).status_code, 429
        )
        self.assertFalse(db.execute("SELECT username FROM users"))

    def test_claim_race_and_forged_origin(self):
        db = self.fresh()
        data = self.payload()
        self.assertEqual(
            self.client.post(
                "/api/setup/claim",
                headers={"Origin": "https://untrusted.example"},
                json=data,
            ).status_code,
            403,
        )
        failure = self.client.post(
            "/api/setup/claim", json={**data, "username": "bad name"}
        )
        self.assertEqual(failure.status_code, 400)
        self.assertNotIn(data["code"], failure.text)
        self.assertNotIn(data["password"], failure.text)

        def attempt(i):
            try:
                setup.claim(db, setup.Claim(**{**data, "username": f"owner{i}"}))
                return True
            except setup.SetupConflict:
                return False

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sum(workers.map(attempt, range(2))), 1)
        self.assertEqual(
            db.execute("SELECT count(*) FROM users WHERE role='root'"), [(1,)]
        )

    def test_existing_database_without_admin_never_opens_setup(self):
        self.path.write_bytes(self.base.read_bytes())
        with self.assertRaisesRegex(RuntimeError, "no administrator"):
            self.start()
        self.assertFalse(self.code.exists())

    def test_claim_rolls_back_on_admin_write_failure(self):
        db = self.fresh()
        data = setup.Claim(**self.payload())
        db.execute(
            "CREATE TRIGGER reject_first_admin BEFORE INSERT ON users BEGIN SELECT RAISE(ABORT,'fixture'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            setup.claim(db, data)
        self.assertTrue(self.code.exists())
        self.assertTrue(setup.status(db)["claimRequired"])
        db.execute("DROP TRIGGER reject_first_admin")
        self.assertEqual(setup.claim(db, data), data.username)

    def test_downloads_require_root_and_same_origin(self):
        db = self.fresh()
        path = "/api/admin/downloads"
        retry = path + "/missing/retry"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.client.post("/api/setup/claim", json=self.payload())
        self.assertEqual(self.client.get(path).json()["jobs"], [])
        self.assertEqual(self.client.post(retry).status_code, 409)
        self.assertEqual(
            self.client.post(
                retry, headers={"Origin": "https://invalid.example"}
            ).status_code,
            403,
        )
        self.operator(db)
        self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.client.post(retry).status_code, 403)

    def test_nonroot_and_cross_origin_cannot_finish(self):
        db = self.fresh()
        self.assertEqual(
            self.client.post("/api/setup/claim", json=self.payload()).status_code, 200
        )
        self.assertEqual(
            self.client.post(
                "/api/admin/setup/complete",
                headers={"Origin": "https://invalid.example"},
            ).status_code,
            403,
        )
        self.operator(db)
        self.assertEqual(self.client.get("/api/admin/setup").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/setup/complete").status_code, 403)
        self.assertEqual(setup.status(db)["state"], "configuring")
