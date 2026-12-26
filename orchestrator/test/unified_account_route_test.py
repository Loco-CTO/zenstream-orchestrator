import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream import client_routes
from api.zenstream.application_routes import router as dashboard_router
from api.zenstream.client_routes import router as client_router
from api.zenstream.library_routes import router as library_router
from app.config import Config
from app.database import DatabaseHandler
from app.models.account import Account
from fastapi import FastAPI
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "http://127.0.0.1:19094"
PASSWORD = "unified-account-test-password"


class UnifiedAccountRouteTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(client_routes._RATE_LIMIT_EVENTS, clear=True))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        database = Path(temp.name, "unified.db")
        migration = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
        migration.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        migration.set_main_option("sqlalchemy.url", f"sqlite:///{database.as_posix()}")
        command.upgrade(migration, "head")
        self.db = DatabaseHandler("sqlite", {}, str(database))
        self.addCleanup(self.db.close)
        config_patch = patch.object(Config(), "_database", self.db)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        app = FastAPI()
        app.include_router(dashboard_router)
        app.include_router(client_router)
        app.include_router(library_router)
        self.client = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.addCleanup(self.client.close)
        account = Account(self.db)
        self.ids = {}
        for name, role in (
            ("owner", "root"),
            ("manager", "admin"),
            ("viewer", "member"),
        ):
            user = account.create(name, PASSWORD)
            self.ids[name] = user["id"]
            self.db.execute("UPDATE users SET role=? WHERE id=?", (role, user["id"]))

    def login(self, name, *, admin=False):
        response = self.client.post(
            "/api/admin/login" if admin else "/api/auth/browser-login",
            json={"username": name, "password": PASSWORD},
            headers={"X-ZenStream-Auth-Flow": "refresh-v1"},
        )
        self.assertEqual(response.status_code, 202 if admin else 200, response.text)

    def test_admin_login_shares_media_session_and_logout_revokes(self):
        self.login("owner", admin=True)
        self.assertIsNotNone(self.client.cookies.get("zenstream-session-19094"))
        self.assertIsNotNone(self.client.cookies.get("zenstream-refresh-19094"))
        self.assertIsNone(self.client.cookies.get("zenstream-admin-session"))
        self.assertEqual(
            self.client.get("/api/auth/me").json()["user"]["id"], self.ids["owner"]
        )
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 200)
        self.db.execute(
            "UPDATE user_sessions SET access_expires_at='2000-01-01' WHERE user_id=?",
            (self.ids["owner"],),
        )
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 401)
        with patch.dict(
            "os.environ", {"SECRET_KEY": "isolated-browser-refresh-fixture"}
        ):
            refreshed = self.client.post(
                "/api/auth/refresh", json={"refreshAttemptId": str(uuid.uuid4())}
            )
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertTrue(
                self.client.get("/api/auth/bootstrap").json()["canAdminister"]
            )
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 200)
        unusable = self.client.patch(
            "/api/admin/profile",
            json={"password": "        ", "currentPassword": PASSWORD},
        )
        self.assertEqual(unusable.status_code, 400)
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 200)
        self.assertEqual(self.client.post("/api/admin/logout").status_code, 204)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_browser_admin_session_works_in_library_router_but_member_does_not(self):
        self.login("owner")
        self.assertEqual(self.client.get("/api/admin/libraries").status_code, 200)
        self.login("viewer")
        self.assertEqual(self.client.get("/api/admin/libraries").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 403)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)

    def test_browser_login_does_not_issue_session_after_concurrent_password_change(
        self,
    ):
        verified = Event()
        continue_login = Event()
        verify = Account._authenticate_password_row
        replacement = "replacement-fixture-password"

        def pause_after_verification(account, username, password):
            proof = verify(account, username, password)
            self.assertIsNotNone(proof)
            verified.set()
            if not continue_login.wait(timeout=10):
                raise TimeoutError("The fixture did not finish the password change.")
            return proof

        with (
            patch.object(
                Account, "_authenticate_password_row", pause_after_verification
            ),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            login = pool.submit(
                self.client.post,
                "/api/auth/browser-login",
                json={
                    "username": "owner",
                    "password": PASSWORD,
                    "authFlow": "refresh-v1",
                },
            )
            try:
                self.assertTrue(verified.wait(timeout=10))
                Account(self.db).change_password(
                    self.ids["owner"], PASSWORD, replacement, replacement
                )
            finally:
                continue_login.set()
            response = login.result(timeout=10)

        self.assertEqual(response.status_code, 401)
        self.assertNotIn("set-cookie", response.headers)
        self.assertFalse(
            self.db.read_execute(
                "SELECT 1 FROM user_sessions WHERE user_id=?", (self.ids["owner"],)
            )
        )
        new_login = self.client.post(
            "/api/auth/browser-login",
            json={
                "username": "owner",
                "password": replacement,
                "authFlow": "refresh-v1",
            },
        )
        self.assertEqual(new_login.status_code, 200, new_login.text)
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 200)

    def test_legacy_alias_requires_explicit_administrator_sign_in(self):
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES(?,?,0)",
            ("viewer", self.ids["owner"]),
        )
        self.login("viewer")
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 403)
        denied = self.client.post(
            "/api/admin/login", json={"username": "viewer", "password": PASSWORD}
        )
        self.assertEqual(denied.status_code, 403)
        migrated = self.client.post(
            "/api/admin/login",
            json={"username": "viewer", "password": PASSWORD, "legacyUsername": True},
        )
        self.assertEqual(migrated.status_code, 202, migrated.text)
        self.assertEqual(migrated.json()["username"], "owner")
        self.assertEqual(
            self.client.get("/api/auth/me").json()["user"]["id"], self.ids["owner"]
        )

    def test_admin_mutation_requires_cookie_origin_and_valid_target_role(self):
        self.login("manager")
        target = f"/api/admin/users/{self.ids['owner']}"
        self.assertEqual(
            self.client.post(
                target + "/reset-password",
                json={"password": "fixture-new-password", "currentPassword": PASSWORD},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(target, json={"disabled": True}).status_code, 403
        )
        member = f"/api/admin/users/{self.ids['viewer']}"
        self.assertEqual(
            self.client.patch(
                member,
                json={"disabled": True},
                headers={"Origin": "https://different.example"},
            ).status_code,
            403,
        )
        # Native media credentials do not act as dashboard cookie authentication.
        token = Account(self.db).create_session(self.ids["owner"])["token"]
        with TestClient(app=self.client.app, base_url=ORIGIN) as native:
            self.assertEqual(
                native.get(
                    "/api/admin/profile", headers={"Authorization": f"Bearer {token}"}
                ).status_code,
                401,
            )

    def test_promote_revokes_old_viewer_session_and_protects_last_root(self):
        token = Account(self.db).create_session(self.ids["viewer"])["token"]
        self.login("owner")
        path = f"/api/admin/users/{self.ids['viewer']}/role"
        self.assertEqual(self.client.put(path, json={"role": "admin"}).status_code, 403)
        self.assertEqual(
            self.client.put(
                path, json={"role": "admin", "currentPassword": PASSWORD}
            ).status_code,
            200,
        )
        self.assertIsNone(Account(self.db).authenticate_token(token))
        self.assertEqual(
            self.client.put(
                f"/api/admin/users/{self.ids['owner']}/role",
                json={"role": "member", "currentPassword": PASSWORD},
            ).status_code,
            409,
        )
        self.login("viewer")
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 200)

    def test_legacy_role_transfer_requires_proof_of_both_accounts(self):
        owner = self.ids["owner"]
        viewer = self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO account_preferences(user_id,locale) VALUES(?,'ja')", (viewer,)
        )
        destination_session = Account(self.db).create_session(viewer)["token"]
        self.login("owner", admin=True)
        self.assertTrue(self.client.get("/api/admin/profile").json()["legacy_imported"])
        path = "/api/admin/accounts/transfer-legacy-role"
        body = {
            "currentPassword": PASSWORD,
            "targetUsername": "viewer",
            "targetPassword": "incorrect-fixture-password",
        }
        self.assertEqual(self.client.post(path, json=body).status_code, 403)
        self.assertEqual(Account(self.db).role_for_user(owner), "root")
        self.assertEqual(Account(self.db).role_for_user(viewer), "member")
        body["targetPassword"] = PASSWORD
        self.assertEqual(self.client.post(path, json=body).status_code, 200)
        self.assertEqual(self.client.get("/api/admin/profile").status_code, 401)
        self.assertIsNone(Account(self.db).authenticate_token(destination_session))
        self.assertEqual(Account(self.db).role_for_user(owner), "member")
        self.assertEqual(Account(self.db).role_for_user(viewer), "root")
        self.assertEqual(
            self.db.read_execute("SELECT user_id,locale FROM account_preferences"),
            [(viewer, "ja")],
        )
        self.login("viewer")
        self.assertEqual(self.client.get("/api/admin/profile").json()["id"], viewer)
