import sqlite3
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
from api.zenstream.bazarr_routes import router as bazarr_router
from api.zenstream.client_routes import router as client_router
from api.zenstream.library_routes import router as library_router
from api.zenstream.offline_routes import router as offline_router
from app.config import Config
from app.database import DatabaseHandler
from app.models.account import Account
from fastapi import FastAPI, HTTPException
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
        self.database_path = str(database)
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
        app.include_router(bazarr_router)
        app.include_router(library_router)
        app.include_router(offline_router)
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

    def test_live_session_upload_permission_changes_are_enforced(self):
        self.login("viewer")
        path = "/api/catalog/items/item/bazarr/upload"
        data = {
            "sourceId": "source",
            "language": "en",
            "forced": "false",
            "hi": "false",
        }
        files = {"file": ("test.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")}
        self.assertEqual(
            self.client.post(path, data=data, files=files).status_code, 403
        )
        flags = {"allowSubtitleUploads": True, "allowSubtitleReplacement": False}
        account = Account(self.db)
        account.set_subtitle_permissions(
            self.ids["viewer"],
            flags,
            actor_id=self.ids["owner"],
            current_password=PASSWORD,
        )
        with patch(
            "api.zenstream.bazarr_routes._upload", return_value={"state": "processing"}
        ) as dispatch:
            self.assertEqual(
                self.client.post(path, data=data, files=files).status_code, 202
            )
            dispatch.assert_called_once()
        flags["allowSubtitleUploads"] = False
        account.set_subtitle_permissions(
            self.ids["viewer"],
            flags,
            actor_id=self.ids["owner"],
            current_password=PASSWORD,
        )
        self.assertEqual(
            self.client.post(path, data=data, files=files).status_code, 403
        )

    def test_existing_session_observes_subtitle_permission_changes(self):
        self.login("viewer")
        path = "/api/auth/me"

        def read_permissions():
            return self.client.get(path).json()["user"]["subtitlePermissions"]

        self.assertEqual(
            read_permissions(),
            {"allowSubtitleUploads": False, "allowSubtitleReplacement": False},
        )
        viewer = self.ids["viewer"]
        self.db.execute(
            "UPDATE user_subtitle_permissions SET allow_upload=1,allow_replacement=1 WHERE user_id=?",
            (viewer,),
        )
        self.assertEqual(
            read_permissions(),
            {"allowSubtitleUploads": True, "allowSubtitleReplacement": True},
        )
        self.db.execute(
            "UPDATE user_subtitle_permissions SET allow_upload=0,allow_replacement=0 WHERE user_id=?",
            (viewer,),
        )
        self.assertEqual(
            read_permissions(),
            {"allowSubtitleUploads": False, "allowSubtitleReplacement": False},
        )

    def test_subtitle_permissions_default_disabled_and_upload_is_independent(self):
        viewer = self.ids["viewer"]
        self.db.execute(
            "DELETE FROM user_subtitle_permissions WHERE user_id=?", (viewer,)
        )
        self.login("owner", admin=True)
        users = self.client.get("/api/admin/users").json()["users"]
        existing = next(user for user in users if user["id"] == viewer)
        self.assertEqual(
            existing["subtitlePermissions"],
            {
                "allowSubtitleUploads": False,
                "allowSubtitleReplacement": False,
            },
        )
        default_user = self.client.post(
            "/api/admin/users", json={"username": "default-user", "password": PASSWORD}
        )
        self.assertEqual(default_user.status_code, 201, default_user.text)
        self.assertEqual(
            default_user.json()["subtitlePermissions"],
            {
                "allowSubtitleUploads": False,
                "allowSubtitleReplacement": False,
            },
        )
        created = self.client.post(
            "/api/admin/users",
            json={
                "username": "new-user",
                "password": PASSWORD,
                "subtitlePermissions": {
                    "allowSubtitleUploads": True,
                    "allowSubtitleReplacement": False,
                },
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(
            created.json()["subtitlePermissions"],
            {
                "allowSubtitleUploads": True,
                "allowSubtitleReplacement": False,
            },
        )
        rejected = self.client.post(
            "/api/admin/users",
            json={
                "username": "invalid-user",
                "password": PASSWORD,
                "subtitlePermissions": {
                    "allowSubtitleUploads": False,
                    "allowSubtitleReplacement": True,
                },
            },
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIsNone(Account(self.db)._row(username="invalid-user"))
        invalid_permissions = self.client.post(
            "/api/admin/users",
            json={
                "username": "invalid-permissions-user",
                "password": PASSWORD,
                "subtitlePermissions": [],
            },
        )
        self.assertEqual(invalid_permissions.status_code, 400)
        self.assertIsNone(Account(self.db)._row(username="invalid-permissions-user"))

    def test_permission_storage_failure_rolls_back_user_creation(self):
        account = Account(self.db)
        self.db.execute(
            "CREATE TRIGGER fail_subtitle_permissions BEFORE INSERT ON user_subtitle_permissions "
            "BEGIN SELECT RAISE(ABORT,'permission storage failure'); END"
        )
        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "permission storage failure"
        ):
            account.create("not-created", PASSWORD)
        self.assertIsNone(account._row(username="not-created"))
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM users WHERE username='not-created'"
            ),
            [(0,)],
        )
        with self.assertRaisesRegex(ValueError, "Username is already in use"):
            account.create("viewer", PASSWORD)

    def test_subtitle_permission_updates_enforce_roles_and_dependency(self):
        viewer, manager = self.ids["viewer"], self.ids["manager"]
        path = f"/api/admin/users/{viewer}/subtitle-permissions"
        flags = {"allowSubtitleUploads": True, "allowSubtitleReplacement": False}
        self.login("viewer")
        self.assertEqual(
            self.client.put(path, json={"subtitlePermissions": flags}).status_code, 403
        )
        self.login("manager", admin=True)
        self.assertEqual(
            self.client.put(path, json={"subtitlePermissions": flags}).status_code, 200
        )
        self.assertEqual(Account(self.db).subtitle_permissions(viewer), flags)
        both = {"allowSubtitleUploads": True, "allowSubtitleReplacement": True}
        self.assertEqual(
            self.client.put(path, json={"subtitlePermissions": both}).status_code, 200
        )
        self.assertEqual(Account(self.db).subtitle_permissions(viewer), both)
        self.assertEqual(
            self.client.put(path, json={"subtitlePermissions": flags}).status_code, 200
        )
        invalid = {"allowSubtitleUploads": False, "allowSubtitleReplacement": True}
        self.assertEqual(
            self.client.put(path, json={"subtitlePermissions": invalid}).status_code,
            400,
        )
        self.assertEqual(Account(self.db).subtitle_permissions(viewer), flags)
        manager_path = f"/api/admin/users/{manager}/subtitle-permissions"
        self.assertEqual(
            self.client.put(
                manager_path, json={"subtitlePermissions": flags}
            ).status_code,
            403,
        )
        self.login("owner", admin=True)
        self.assertEqual(
            self.client.put(
                manager_path, json={"subtitlePermissions": flags}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                manager_path,
                json={"subtitlePermissions": flags, "currentPassword": PASSWORD},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.put(
                path, json={"subtitlePermissions": {"allowSubtitleUploads": True}}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.put(
                path,
                json={
                    "subtitlePermissions": {
                        "allowSubtitleUploads": "true",
                        "allowSubtitleReplacement": False,
                    }
                },
            ).status_code,
            400,
        )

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

    def test_auth_me_distinguishes_refresh_rejection_and_session_revocation(self):
        login = self.client.post(
            "/api/auth/browser-login",
            json={"username": "viewer", "password": PASSWORD, "authFlow": "refresh-v1"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        path = "/api/auth/me"
        viewer = self.ids["viewer"]
        access_cookie = "zenstream-session-19094"
        refresh_cookie = "zenstream-refresh-19094"
        access_token = self.client.cookies.get(access_cookie)
        refresh_token = self.client.cookies.get(refresh_cookie)
        self.assertIsNotNone(refresh_token)
        self.assertEqual(self.client.get(path).json()["user"]["id"], viewer)

        self.db.execute(
            "UPDATE user_sessions SET access_expires_at='2000-01-01' WHERE user_id=?",
            (viewer,),
        )
        for expiry, revoked_at in (("2000-01-01", None), ("2099-01-01", "2026-01-01")):
            with self.subTest(expiry=expiry, revoked_at=revoked_at):
                self.db.execute(
                    "UPDATE user_refresh_tokens SET expires_at=?,revoked_at=? WHERE user_id=?",
                    (expiry, revoked_at, viewer),
                )
                refresh = self.client.post("/api/auth/refresh")
                self.assertEqual(refresh.status_code, 401)
                self.assertEqual(
                    refresh.json(), {"detail": "Refresh token is invalid."}
                )
                response = self.client.get(path)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(
                    response.json(), {"detail": "Authentication required."}
                )

        self.client.cookies.clear()
        self.client.cookies.set(refresh_cookie, "unknown-refresh-token")
        refresh = self.client.post("/api/auth/refresh")
        self.assertEqual(refresh.status_code, 401)
        self.assertEqual(refresh.json(), {"detail": "Refresh token is invalid."})
        response = self.client.get(path)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "Authentication required."})

        self.client.cookies.clear()
        self.client.cookies.set(refresh_cookie, refresh_token)
        Account(self.db).revoke(access_token)
        instance_id = self.db.read_execute(
            "SELECT instance_id FROM offline_server WHERE id=1"
        )[0][0]
        for token in (None, "unknown-access-token", access_token):
            with self.subTest(credential=token is not None):
                self.client.cookies.clear()
                self.client.cookies.set(refresh_cookie, refresh_token)
                if token:
                    self.client.cookies.set(access_cookie, token)
                response = self.client.get(path)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers.get("cache-control"), "no-store")
                self.assertEqual(
                    response.json(),
                    {
                        "detail": {
                            "code": "SESSION_REVOKED",
                            "accountId": viewer,
                            "serverInstanceId": instance_id,
                        }
                    },
                )

        other_account = self.ids["manager"]
        other = Account(self.db).create_session(other_account)
        self.db.execute(
            "UPDATE user_sessions SET access_expires_at='2000-01-01' WHERE user_id=?",
            (other_account,),
        )
        response = self.client.get(
            path, headers={"Authorization": f"Bearer {other['token']}"}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "Authentication required."})

    def test_removing_a_device_keeps_confirmed_revocation_available(self):
        viewer = self.ids["viewer"]
        session = Account(self.db).create_session(
            viewer, {"deviceId": "revoked-test-device"}
        )
        device = self.db.read_execute(
            "SELECT device_id FROM user_sessions WHERE id=?", (session["sessionId"],)
        )[0][0]
        self.login("owner", admin=True)
        removed = self.client.delete(f"/api/admin/devices/{device}")
        self.assertEqual(removed.status_code, 200, removed.text)
        response = self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {session['token']}"}
        )
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(response.json()["detail"]["code"], "SESSION_REVOKED")
        self.assertEqual(response.json()["detail"]["accountId"], viewer)
        self.assertEqual(
            self.db.read_execute("SELECT id FROM user_devices WHERE id=?", (device,)),
            [],
        )

    def test_auth_me_distinguishes_account_disablement_from_service_failure(self):
        self.login("viewer")
        viewer = self.ids["viewer"]
        path = "/api/auth/me"
        self.db.execute("UPDATE users SET disabled=1 WHERE id=?", (viewer,))
        response = self.client.get(path)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"]["code"], "SESSION_REVOKED")
        self.assertEqual(response.json()["detail"]["accountId"], viewer)

        with patch.object(
            Account,
            "authenticate_token",
            side_effect=HTTPException(503, "Fixture outage."),
        ):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "Fixture outage."})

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

    def test_administrator_login_uses_only_current_account_credentials(self):
        response = self.client.post(
            "/api/admin/login", json={"username": "viewer", "password": PASSWORD}
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            "/api/admin/login",
            json={"username": "viewer", "password": PASSWORD, "legacyUsername": True},
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/api/admin/login", json={"username": "owner", "password": PASSWORD}
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["username"], "owner")
        self.assertNotIn(
            "legacy_imported", self.client.get("/api/admin/profile").json()
        )
        self.assertEqual(
            self.db.execute(
                "SELECT name FROM sqlite_master WHERE name='legacy_admin_identities'"
            ),
            [],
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

    def test_removed_root_transfer_actions_cannot_mutate_accounts(self):
        self.login("owner", admin=True)
        before = self.db.execute("SELECT id,role,disabled FROM users ORDER BY id")
        paths = (
            "/api/admin/accounts/consolidation-preview",
            "/api/admin/accounts/consolidation-preparations",
            "/api/admin/accounts/consolidation-preparations/example/cancel",
            "/api/admin/accounts/transfer-legacy-role",
            "/api/account/consolidation-preparations/example/observe",
            "/api/account/consolidation-preparations/example/stage",
            "/api/account/consolidation-preparations/example/review",
            "/api/account/consolidation-preparations/example/approve",
            "/api/account/consolidation-preparations/example/commit",
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertIn(self.client.post(path, json={}).status_code, (404, 405))
        self.assertEqual(
            self.db.execute("SELECT id,role,disabled FROM users ORDER BY id"), before
        )
