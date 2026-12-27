import sqlite3
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream import client_routes
from api.zenstream.application_routes import router as dashboard_router
from api.zenstream.bazarr_routes import router as bazarr_router
from api.zenstream.client_routes import router as client_router
from api.zenstream.library_routes import router as library_router
from api.zenstream.offline_routes import router as offline_router
from app.account_consolidation_devices import (
    VerifiedNativeStage,
    record_verified_native_stage,
)
from app.account_consolidation_review import AccountConsolidationReview, ReviewedPlan
from app.account_consolidation_transfer import (
    AccountConsolidationTransfer,
    describe_server_transfer,
)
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

    def test_consolidation_preview_requires_both_passwords_and_changes_nothing(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) "
            "VALUES('owned-selection',?,'movie-root','movie','en','ready',CURRENT_TIMESTAMP)",
            (viewer,),
        )
        self.db.execute(
            "INSERT INTO libraries(id,name,type,created_at,updated_at) VALUES('shared-library','Shared','collection',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        for user in (owner, viewer):
            self.db.execute(
                "INSERT INTO user_library_access(user_id,library_id,created_at) VALUES(?,'shared-library',CURRENT_TIMESTAMP)",
                (user,),
            )
            self.db.execute(
                "INSERT OR IGNORE INTO account_preferences(user_id) VALUES(?)", (user,)
            )
            self.db.execute(
                "INSERT INTO user_avatars(user_id,version,file_format,created_at,updated_at) "
                "VALUES(?,'fixture','webp',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
                (user,),
            )
        self.db.execute(
            "INSERT INTO libraries(id,name,type,created_at,updated_at) VALUES('source-library','Source','collection',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        self.db.execute(
            "INSERT INTO user_library_access(user_id,library_id,created_at) VALUES(?,'source-library',CURRENT_TIMESTAMP)",
            (owner,),
        )
        self.login("owner", admin=True)
        path = "/api/admin/accounts/consolidation-preview"
        body = {
            "currentPassword": PASSWORD,
            "targetUsername": "viewer",
            "targetPassword": PASSWORD,
        }
        self.assertEqual(
            self.client.post(
                path, json=body, headers={"Origin": "https://other.invalid"}
            ).status_code,
            403,
        )
        bad = self.client.post(path, json=body | {"targetPassword": "wrong-password"})
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(
            self.client.post(
                path, json=body | {"currentPassword": "wrong-password"}
            ).status_code,
            403,
        )
        response = self.client.post(path, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        preview = response.json()
        self.assertEqual(preview["version"], 1)
        self.assertFalse(preview["transferAvailable"])
        self.assertFalse(preview["serverRecordsComplete"])
        self.assertEqual(preview["deviceLocalData"], "unknown")
        self.assertEqual(preview["source"]["id"], owner)
        self.assertEqual(preview["destination"]["id"], viewer)
        self.assertEqual(
            preview["serverRecords"]["offlineSelections"],
            {"source": 0, "destination": 1},
        )
        self.assertEqual(preview["overlaps"]["libraryGrants"], 1)
        self.assertEqual(preview["overlaps"]["preferences"], 1)
        self.assertEqual(preview["overlaps"]["avatars"], 1)
        self.assertEqual(preview["sourceOnlyLibraryIds"], ["source-library"])
        self.assertEqual(
            preview["currentRoles"], {"source": "root", "destination": "member"}
        )
        self.assertEqual(Account(self.db).role_for_user(owner), "root")
        self.assertEqual(Account(self.db).role_for_user(viewer), "member")
        self.assertEqual(
            self.db.read_execute(
                "SELECT user_id FROM offline_selections WHERE id='owned-selection'"
            ),
            [(viewer,)],
        )

    def test_consolidation_preview_rejects_stale_destination_proof(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        token = account.create_session(owner)["token"]
        read = account._row

        def change_after_read(*, user_id=None, username=None, read_only=False):
            row = read(user_id=user_id, username=username, read_only=read_only)
            if username == "viewer":
                self.db.execute(
                    "UPDATE users SET password='changed-after-proof' WHERE id=?",
                    (viewer,),
                )
            return row

        with (
            patch.object(account, "_row", side_effect=change_after_read),
            self.assertRaises(PermissionError),
        ):
            account.preview_legacy_consolidation(
                owner, PASSWORD, "viewer", PASSWORD, token
            )
        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")

    def test_consolidation_preview_rejects_non_root_session(self):
        self.login("viewer")
        response = self.client.post(
            "/api/admin/accounts/consolidation-preview",
            json={
                "currentPassword": PASSWORD,
                "targetUsername": "owner",
                "targetPassword": PASSWORD,
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("serverRecords", response.text)

    def test_repaired_legacy_0083_can_prepare_without_moving_account_data(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.db.execute(
            "UPDATE user_subtitle_permissions SET allow_upload=1,allow_replacement=1 "
            "WHERE user_id=?",
            (viewer,),
        )
        self.db.execute(
            "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) VALUES('legacy-selection',?,'root','movie','en','ready',CURRENT_TIMESTAMP)",
            (viewer,),
        )
        with self.db.transaction() as cursor:
            for table in (
                "account_consolidation_approvals",
                "account_consolidation_receipts",
                "account_consolidation_reviews",
                "account_sync_receipts",
                "account_consolidation_sync_snapshots",
                "account_consolidation_epoch_snapshots",
                "account_consolidation_observations",
                "account_consolidation_preparations",
            ):
                cursor.execute(f"DROP TABLE {table}")
            cursor.execute(
                "UPDATE alembic_version SET version_num='0083_subtitle_pending'"
            )
        migration = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
        migration.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        migration.set_main_option(
            "sqlalchemy.url", f"sqlite:///{Path(self.db.db_file).as_posix()}"
        )
        command.upgrade(migration, "head")

        self.login("owner", admin=True)
        response = self.client.post(
            "/api/admin/accounts/consolidation-preparations",
            json={
                "currentPassword": PASSWORD,
                "targetUsername": "viewer",
                "targetPassword": PASSWORD,
                "requestId": str(uuid.uuid4()),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["transferAvailable"])
        self.assertEqual(
            self.db.read_execute(
                "SELECT user_id FROM offline_selections WHERE id='legacy-selection'"
            ),
            [(viewer,)],
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT allow_upload,allow_replacement FROM user_subtitle_permissions WHERE user_id=?",
                (viewer,),
            ),
            [(1, 1)],
        )
        self.assertEqual(Account(self.db).role_for_user(owner), "root")
        self.assertEqual(Account(self.db).role_for_user(viewer), "member")

    def test_consolidation_transfer_rolls_back_and_recovers_committed_receipt(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
            "VALUES('library','TV','tv_series','/series','2026-01-01','2026-01-01')"
        )
        self.db.execute(
            "INSERT INTO library_entities(id,library_id,entity_type,created_at,updated_at) "
            "VALUES('series','library','series','2026-01-01','2026-01-01')"
        )
        self.db.execute(
            "INSERT INTO user_library_access(user_id,library_id,created_at) "
            "VALUES(?,'library','2026-01-01')",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO library_entities(id,library_id,parent_id,entity_type,created_at,updated_at) "
            "VALUES('episode','library','series','episode','2026-01-01','2026-01-01')"
        )
        for principal, entity, favorite, position in (
            (owner, "series", 1, 40),
            (owner, "episode", 1, 30),
            (viewer, "series", 0, 12),
        ):
            self.db.execute(
                "INSERT INTO user_item_state(user_id,entity_id,favorite,position_seconds,updated_at) "
                "VALUES(?,?,?,?,'2026-01-01')",
                (principal, entity, favorite, position),
            )
        self.db.execute(
            "INSERT INTO account_sync_epochs(user_id,history_epoch) VALUES(?,1)",
            (viewer,),
        )
        self.db.execute(
            "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) "
            "VALUES('selection',?,'series','series','en','ready','2026-01-01')",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO user_playlists(id,user_id,name,is_private,share_token,created_at,updated_at) "
            "VALUES('playlist',?,'My playlist',0,'old-public-link','2026-01-01','2026-01-01')",
            (owner,),
        )
        account = Account(self.db)
        owner_session = account.create_session(owner)["token"]
        viewer_session = account.create_session(viewer)["token"]
        operation = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), owner_session
        )["operationId"]

        def get_receipt(session):
            return self.client.get(
                f"/api/account/consolidation-preparations/{operation}/receipt",
                headers={"Authorization": f"Bearer {session}"},
            )

        def resolve_plan(cursor, _operation, source, destination):
            return ReviewedPlan(
                "0" * 64,
                describe_server_transfer(cursor, source, destination),
                {},
                {
                    "server": {
                        "favorite": "preserve-either-favorite",
                        "playback": "retain-destination",
                        "other": "retain-destination",
                    },
                },
            )

        gate = AccountConsolidationReview(account, resolve_plan)
        transfer = AccountConsolidationTransfer(gate)
        review_id = gate.review(operation, owner, owner_session)["reviewId"]
        for principal, session in ((owner, owner_session), (viewer, viewer_session)):
            gate.approve(operation, review_id, principal, session, PASSWORD)

        self.db.execute(
            "CREATE TRIGGER fail_transfer_receipt BEFORE INSERT ON account_consolidation_receipts "
            "BEGIN SELECT RAISE(ABORT,'simulated commit failure'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated commit failure"):
            transfer.commit(operation, review_id, owner, owner_session)
        self.assertEqual(
            self.db.read_execute("SELECT user_id FROM offline_selections"), [(owner,)]
        )
        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")
        self.assertEqual(get_receipt(viewer_session).status_code, 404)
        self.db.execute("DROP TRIGGER fail_transfer_receipt")

        receipt = transfer.commit(operation, review_id, owner, owner_session)
        self.assertEqual(receipt["transferred"]["selections"], 1)
        self.assertEqual(
            self.db.read_execute("SELECT user_id FROM offline_selections"), [(viewer,)]
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT user_id,is_private,share_token FROM user_playlists"
            ),
            [(viewer, 1, None)],
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT field,revision FROM account_sync_fields "
                "WHERE user_id=? AND target_id='playlist' ORDER BY field",
                (viewer,),
            ),
            [("create", 1), ("description", 1), ("name", 1), ("order", 1)],
        )
        self.assertEqual(account.role_for_user(viewer), "root")
        self.assertEqual(
            self.db.read_execute("SELECT disabled FROM users WHERE id=?", (owner,)),
            [(1,)],
        )
        self.assertEqual(account.library_ids(viewer), ["library"])
        with self.assertRaisesRegex(ValueError, "retired by a completed consolidation"):
            account.set_disabled(
                owner, False, actor_id=viewer, current_password=PASSWORD
            )
        self.assertEqual(
            self.db.read_execute(
                "SELECT entity_id,favorite,position_seconds FROM user_item_state "
                "WHERE user_id=? ORDER BY entity_id",
                (viewer,),
            ),
            [("episode", 1, 0.0), ("series", 1, 12.0)],
        )
        with self.assertRaises(PermissionError):
            transfer.commit(operation, review_id, owner, owner_session)
        self.assertEqual(get_receipt(viewer_session).status_code, 401)
        self.assertEqual(get_receipt(owner_session).status_code, 401)

        restarted = DatabaseHandler("sqlite", {}, self.database_path)
        self.addCleanup(restarted.close)
        restarted_account = Account(restarted)
        with patch.object(Config(), "_database", restarted):
            recovered = get_receipt(restarted_account.create_session(viewer)["token"])
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.headers["Cache-Control"], "no-store")
            self.assertEqual(recovered.json(), receipt)
            stranger = self.ids["manager"]
            self.assertEqual(
                get_receipt(
                    restarted_account.create_session(stranger)["token"]
                ).status_code,
                404,
            )

    def test_consolidation_native_stages_require_bound_live_sessions_and_drain(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        account = Account(self.db)
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO user_playlists(id,user_id,name,created_at,updated_at) "
            "VALUES('verified-playlist',?,'Native recovery','2026-01-01','2026-01-01')",
            (owner,),
        )
        metadata = {"deviceId": "installation", "clientName": "ZenStream Android"}
        owner_session = account.create_session(owner, device_metadata=metadata)["token"]
        viewer_session = account.create_session(viewer, device_metadata=metadata)[
            "token"
        ]
        server_id = self.db.read_execute(
            "SELECT instance_id FROM offline_server WHERE id=1"
        )[0][0]

        def sync_operation(sequence, device="installation"):
            return {
                "serverInstanceId": server_id,
                "deviceId": device,
                "operations": [
                    {
                        "id": str(uuid.uuid4()),
                        "sequence": sequence,
                        "kind": "favorite",
                        "targetId": "missing",
                        "activityMs": 0,
                    }
                ],
            }

        def sync(token, operation):
            return self.client.post(
                "/api/account/sync",
                json=operation,
                headers={"Authorization": f"Bearer {token}"},
            )

        first = sync_operation(1)
        response = sync(owner_session, first)
        self.assertEqual(response.status_code, 200, response.text)
        preparation = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), owner_session
        )
        operation = preparation["operationId"]
        gate = AccountConsolidationReview(account)
        path = f"/api/account/consolidation-preparations/{operation}"

        def post(action, session, data=None):
            return self.client.post(
                f"{path}/{action}",
                headers={"Authorization": f"Bearer {session}"},
                json=data,
            )

        self.assertEqual(post("review", owner_session).status_code, 409)
        with self.assertRaisesRegex(ValueError, "reconciliation is incomplete"):
            gate.review(operation, owner, owner_session)
        native_stage = VerifiedNativeStage(
            operation,
            server_id,
            "installation",
            "installation",
            1,
            first["operations"][0]["id"],
            uuid.uuid4(),
            "0" * 64,
            (("overlap", "keep-source"),),
        )
        with self.assertRaisesRegex(ValueError, "verified device binding"):
            record_verified_native_stage(
                account, owner, owner_session, replace(native_stage, sync_id="unknown")
            )
        with self.assertRaisesRegex(ValueError, "acknowledged cursor"):
            record_verified_native_stage(
                account, owner, owner_session, replace(native_stage, receipt_id=None)
            )
        native_proof = {
            "version": 1,
            "serverInstanceId": server_id,
            "deviceId": "installation",
            "stageId": str(native_stage.stage_id),
            "stageSecret": "a" * 64,
        }
        source_body = {
            **native_proof,
            "syncDeviceId": "installation",
            "sequence": 1,
            "acknowledgedOperationId": first["operations"][0]["id"],
            "inventoryDigest": "0" * 64,
            "collisions": {"overlap": "keep-source"},
        }
        response = post("stage", owner_session, source_body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["state"], "staged")
        self.assertNotIn("stageSecret", response.json())
        self.assertEqual(sync(owner_session, first).status_code, 200)
        blocked = sync(owner_session, sync_operation(2))
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()["detail"]["code"], "consolidation_sync_staged")
        with self.assertRaisesRegex(ValueError, "reconciliation is incomplete"):
            gate.review(operation, owner, owner_session)
        destination_body = {
            **source_body,
            "sequence": 0,
            "acknowledgedOperationId": None,
        }
        self.assertEqual(
            post(
                "stage",
                viewer_session,
                {**destination_body, "collisions": {"overlap": "keep-destination"}},
            ).status_code,
            200,
        )
        with self.assertRaisesRegex(ValueError, "reconciliation is incomplete"):
            gate.review(operation, owner, owner_session)
        self.assertEqual(
            post("stage", viewer_session, destination_body).status_code, 200
        )
        self.assertEqual(
            post("recover-device", viewer_session, native_proof).json()["state"],
            "pending",
        )
        account.revoke(viewer_session)
        with self.assertRaisesRegex(ValueError, "reconciliation is incomplete"):
            gate.review(operation, owner, owner_session)
        viewer_session = account.create_session(viewer, device_metadata=metadata)[
            "token"
        ]
        self.assertEqual(
            post("stage", viewer_session, destination_body).status_code, 200
        )
        response = post("review", owner_session)
        self.assertEqual(response.status_code, 200, response.text)
        review = response.json()
        self.assertEqual(post("review", viewer_session).json(), review)
        self.assertEqual(
            review["collisionChoices"]["native"],
            {"installation": {"overlap": "keep-source"}},
        )
        review_id = review["reviewId"]
        proof = {"reviewId": review_id, "currentPassword": PASSWORD}
        confirm = {"reviewId": review_id}
        self.assertEqual(
            post("approve", owner_session, proof).json(), {"approved": True}
        )
        self.assertEqual(post("commit", owner_session, confirm).status_code, 403)
        self.assertEqual(
            post("approve", viewer_session, proof).json(), {"approved": True}
        )
        self.assertEqual(post("commit", viewer_session, confirm).status_code, 403)
        response = post("commit", owner_session, confirm)
        self.assertEqual(response.status_code, 200, response.text)
        receipt = response.json()
        self.assertEqual(receipt["state"], "committed")
        self.assertEqual(receipt["destinationAccountId"], viewer)
        self.assertEqual(
            self.db.read_execute(
                "SELECT user_id FROM user_playlists WHERE id='verified-playlist'"
            ),
            [(viewer,)],
        )
        fresh_session = account.create_session(viewer, device_metadata=metadata)[
            "token"
        ]
        recovery = self.client.get(
            f"{path}/receipt", headers={"Authorization": f"Bearer {fresh_session}"}
        )
        self.assertEqual(recovery.json(), receipt)
        self.assertEqual(sync(owner_session, sync_operation(2)).status_code, 401)
        self.assertEqual(
            post("recover-device", viewer_session, native_proof).status_code, 401
        )
        self.assertEqual(
            post(
                "recover-device",
                fresh_session,
                {**native_proof, "stageSecret": "b" * 64},
            ).status_code,
            404,
        )
        self.assertEqual(
            post(
                "recover-device",
                fresh_session,
                {**native_proof, "stageId": str(uuid.uuid4())},
            ).status_code,
            404,
        )
        other_device = account.create_session(
            viewer, device_metadata={**metadata, "deviceId": "different-installation"}
        )["token"]
        self.assertEqual(
            post("recover-device", other_device, native_proof).status_code, 404
        )
        unrelated = account.create_session(
            self.ids["manager"], device_metadata=metadata
        )["token"]
        self.assertEqual(
            post("recover-device", unrelated, native_proof).status_code, 404
        )
        device_recovery = post("recover-device", fresh_session, native_proof)
        self.assertEqual(device_recovery.status_code, 200, device_recovery.text)
        self.assertEqual(
            device_recovery.json(),
            {
                "version": 1,
                "state": "committed",
                "operationId": operation,
                "reviewId": review_id,
                "serverInstanceId": server_id,
                "sourceAccountId": owner,
                "destinationAccountId": viewer,
                "deviceId": "installation",
                "stageId": native_proof["stageId"],
                "inventoryDigest": source_body["inventoryDigest"],
                "collisions": source_body["collisions"],
                "sourceCursor": {
                    "deviceId": "installation",
                    "sequence": 1,
                    "acknowledgedOperationId": source_body["acknowledgedOperationId"],
                },
                "destinationCursor": {
                    "deviceId": "installation",
                    "sequence": 0,
                    "acknowledgedOperationId": None,
                },
            },
        )

    def test_native_recovery_releases_only_on_authenticated_terminal_preparation(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.login("owner", admin=True)
        self.assertEqual(
            self.db.read_execute(
                "SELECT device_key FROM user_devices WHERE user_id=?", (owner,)
            ),
            [("browser-server",)],
        )
        account = Account(self.db)
        metadata = {"deviceId": "installation", "clientName": "ZenStream Android"}
        viewer_session = account.create_session(viewer, device_metadata=metadata)[
            "token"
        ]

        for state in ("expired", "cancelled"):
            with self.subTest(state=state):
                prepared = self.client.post(
                    "/api/admin/accounts/consolidation-preparations",
                    json={
                        "currentPassword": PASSWORD,
                        "targetUsername": "viewer",
                        "targetPassword": PASSWORD,
                        "requestId": str(uuid.uuid4()),
                    },
                )
                self.assertEqual(prepared.status_code, 200, prepared.text)
                current = prepared.json()
                operation = current["operationId"]
                path = f"/api/account/consolidation-preparations/{operation}"
                proof = {
                    "version": 1,
                    "serverInstanceId": current["serverInstanceId"],
                    "deviceId": "installation",
                    "stageId": str(uuid.uuid4()),
                    "stageSecret": "b" * 64,
                }
                bearer = {"Authorization": f"Bearer {viewer_session}"}
                staged = self.client.post(
                    f"{path}/stage",
                    headers=bearer,
                    json={
                        **proof,
                        "syncDeviceId": "installation",
                        "sequence": 0,
                        "acknowledgedOperationId": None,
                        "inventoryDigest": "a" * 64,
                        "collisions": {},
                    },
                )
                self.assertEqual(staged.status_code, 200, staged.text)
                self.db.execute(
                    "UPDATE account_consolidation_native_stages SET expires_at='2000' "
                    "WHERE preparation_id=?",
                    (operation,),
                )
                initial = self.client.post(
                    f"{path}/recover-device", headers=bearer, json=proof
                )
                self.assertEqual(initial.json()["state"], "pending")
                if state == "expired":
                    self.db.execute(
                        "UPDATE account_consolidation_preparations SET expires_at='2000' WHERE id=?",
                        (operation,),
                    )
                else:
                    cancel = self.client.post(
                        f"/api/admin/accounts/consolidation-preparations/{operation}/cancel",
                        json={"currentPassword": PASSWORD},
                    )
                    self.assertEqual(cancel.status_code, 200, cancel.text)
                recover = self.client.post(
                    f"{path}/recover-device", headers=bearer, json=proof
                )
                self.assertEqual(recover.status_code, 200, recover.text)
                self.assertEqual(recover.json()["state"], state)
                self.assertNotIn("sourceCursor", recover.json())

    def test_desktop_continuity_binds_only_latest_exact_ack_and_freezes_original_queue(
        self,
    ):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        account = Account(self.db)
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        device = {"deviceId": "installation", "clientName": "ZenStream Desktop"}
        source_session = account.create_session(owner, device_metadata=device)["token"]
        destination_session = account.create_session(viewer, device_metadata=device)[
            "token"
        ]
        source_headers = {"Authorization": f"Bearer {source_session}"}
        destination_headers = {"Authorization": f"Bearer {destination_session}"}
        capabilities = self.client.get(
            "/api/offline/capabilities", headers=source_headers
        )
        self.assertTrue(capabilities.json()["desktopSyncContinuity"])
        server = capabilities.json()["serverInstanceId"]
        old_id = "legacy-profile-sync"

        def send_sync(sequence, operation_id, device_id=old_id):
            return self.client.post(
                "/api/account/sync",
                headers=source_headers,
                json={
                    "serverInstanceId": server,
                    "deviceId": device_id,
                    "operations": [
                        {
                            "id": operation_id,
                            "sequence": sequence,
                            "kind": "favorite",
                            "targetId": "missing",
                            "activityMs": 0,
                        }
                    ],
                },
            )

        def proof(response):
            self.assertEqual(response.status_code, 200, response.text)
            ack = response.json()["acknowledgements"][0]
            return {
                "serverInstanceId": server,
                "syncDeviceId": old_id,
                "sequence": ack["sequence"],
                "operationId": ack["id"],
                "continuityProof": ack["continuityProof"],
            }

        def bind(payload, headers=source_headers):
            return self.client.post(
                "/api/account/consolidation-device-binding",
                json=payload,
                headers=headers,
            )

        first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
        first = proof(send_sync(1, first_id))
        second = proof(send_sync(2, second_id))
        self.assertEqual(proof(send_sync(2, second_id)), second)
        self.assertEqual(bind(first).status_code, 409)
        self.assertEqual(bind({**second, "continuityProof": "0" * 64}).status_code, 409)
        self.assertEqual(
            bind({**second, "serverInstanceId": "different"}).status_code, 409
        )
        self.assertEqual(bind(second, destination_headers).status_code, 409)
        self.assertEqual(
            bind({**second, "operationId": str(uuid.uuid4())}).status_code, 409
        )
        self.assertEqual(
            bind(second).json(),
            {
                "version": 1,
                "serverInstanceId": server,
                "syncDeviceId": old_id,
                "bound": True,
            },
        )
        self.assertEqual(bind(second).status_code, 200)
        self.assertEqual(
            self.db.read_execute(
                "SELECT device_id,sequence FROM account_sync_devices WHERE user_id=?",
                (owner,),
            ),
            [(old_id, 2)],
        )

        prepared = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), source_session
        )
        native = VerifiedNativeStage(
            prepared["operationId"],
            server,
            "installation",
            old_id,
            2,
            second_id,
            uuid.uuid4(),
            "0" * 64,
            (),
        )
        record_verified_native_stage(account, owner, source_session, native)
        record_verified_native_stage(
            account,
            viewer,
            destination_session,
            replace(native, sync_id="installation", sequence=0, receipt_id=None),
        )
        review = AccountConsolidationReview(account).review(
            prepared["operationId"], owner, source_session
        )
        self.assertEqual(
            review["deviceChanges"]["installation"]["client"], "ZenStream Desktop"
        )
        self.assertEqual(proof(send_sync(2, second_id)), second)
        self.assertEqual(send_sync(3, str(uuid.uuid4())).status_code, 409)
        self.assertEqual(
            send_sync(1, str(uuid.uuid4()), "installation").status_code, 409
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT device_id,sequence FROM account_sync_devices WHERE user_id=?",
                (owner,),
            ),
            [(old_id, 2)],
        )
        another = account.create_session(
            owner, device_metadata={**device, "deviceId": "different-installation"}
        )["token"]
        self.assertEqual(
            bind(second, {"Authorization": f"Bearer {another}"}).status_code, 409
        )

    def test_consolidation_does_not_rebind_historical_desktop_queue(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        account = Account(self.db)
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        metadata = {"deviceId": "installation", "clientName": "ZenStream Desktop"}
        owner_session = account.create_session(owner, device_metadata=metadata)["token"]
        viewer_session = account.create_session(viewer, device_metadata=metadata)[
            "token"
        ]
        self.db.execute(
            "INSERT INTO account_sync_devices(user_id,device_id,sequence) VALUES(?,?,?)",
            (owner, "independent-download-profile-queue", 42),
        )
        preparation = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), owner_session
        )
        operation = preparation["operationId"]
        verified_stage = VerifiedNativeStage(
            operation,
            preparation["serverInstanceId"],
            "installation",
            "installation",
            0,
            None,
            uuid.uuid4(),
            "0" * 64,
            (),
        )
        record_verified_native_stage(account, owner, owner_session, verified_stage)
        record_verified_native_stage(account, viewer, viewer_session, verified_stage)
        with self.assertRaisesRegex(ValueError, "reconciliation is incomplete"):
            AccountConsolidationReview(account).review(operation, owner, owner_session)
        self.assertEqual(
            self.db.read_execute(
                "SELECT device_id,sequence FROM account_sync_devices WHERE user_id=?",
                (owner,),
            ),
            [("independent-download-profile-queue", 42)],
        )

    def test_consolidation_review_requires_exact_plan_and_both_live_approvals(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        owner_session = account.create_session(owner)["token"]
        viewer_session = account.create_session(viewer)["token"]
        preparation = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), owner_session
        )
        operation = preparation["operationId"]
        plan = None

        def resolve_plan(cursor, operation_id, source, destination):
            self.assertTrue(cursor.connection.in_transaction)
            self.assertEqual(
                (operation_id, source, destination), (operation, owner, viewer)
            )
            return plan

        gate = AccountConsolidationReview(account, resolve_plan)
        with self.assertRaisesRegex(ValueError, "reconciliation is incomplete"):
            gate.review(operation, owner, owner_session)
        plan = ReviewedPlan(
            "0" * 64,
            {"libraryGrants": ["project"]},
            {
                "downloadVariants": [
                    {"source": "device-owned-record", "destination": "keep-both"}
                ]
            },
            {"favorite": "destination", "playback": "source"},
        )
        with self.assertRaisesRegex(KeyError, "Review not found"):
            gate.review(operation, viewer, viewer_session)
        review = gate.review(operation, owner, owner_session)
        review_id = review["reviewId"]
        self.assertEqual(gate.review(operation, viewer, viewer_session), review)
        with self.assertRaises(PermissionError):
            gate.approve(operation, review_id, viewer, owner_session, PASSWORD)
        with self.assertRaises(PermissionError):
            gate.approve(operation, review_id, viewer, viewer_session, "wrong")
        with self.assertRaisesRegex(ValueError, "Review this exact plan"):
            gate.approve(operation, str(uuid.uuid4()), viewer, viewer_session, PASSWORD)

        gate.approve(operation, review_id, owner, owner_session, PASSWORD)
        with (
            self.db.transaction() as cursor,
            self.assertRaisesRegex(PermissionError, "Both participants"),
        ):
            gate.require_approvals(cursor, operation, review_id, owner, owner_session)
        gate.approve(operation, review_id, viewer, viewer_session, PASSWORD)
        with self.db.transaction() as cursor:
            approved = gate.require_approvals(
                cursor, operation, review_id, owner, owner_session
            )
            self.assertEqual(approved["collisionChoices"], plan.collision_choices)
            with self.assertRaisesRegex(PermissionError, "Only the source"):
                gate.require_approvals(
                    cursor, operation, review_id, viewer, viewer_session
                )

        plan.collision_choices["favorite"] = "source"
        with (
            self.db.transaction() as cursor,
            self.assertRaisesRegex(ValueError, "plan changed"),
        ):
            gate.require_approvals(cursor, operation, review_id, owner, owner_session)
        plan.collision_choices["favorite"] = "destination"
        gate.approve(operation, review_id, viewer, viewer_session, PASSWORD)
        self.db.execute(
            "UPDATE account_consolidation_approvals SET expires_at='2000' WHERE participant_id=?",
            (viewer,),
        )
        with (
            self.db.transaction() as cursor,
            self.assertRaisesRegex(PermissionError, "Both participants"),
        ):
            gate.require_approvals(cursor, operation, review_id, owner, owner_session)
        gate.approve(operation, review_id, viewer, viewer_session, PASSWORD)
        account.revoke(viewer_session)
        with (
            self.db.transaction() as cursor,
            self.assertRaisesRegex(PermissionError, "Both participants"),
        ):
            gate.require_approvals(cursor, operation, review_id, owner, owner_session)
        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")

    def test_preparation_is_idempotent_cancellable_and_does_not_move_data(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) VALUES('safe-selection',?,'root','movie','en','ready',CURRENT_TIMESTAMP)",
            (viewer,),
        )
        account = Account(self.db)
        source_session = account.create_session(owner)["token"]
        destination_session = account.create_session(viewer)["token"]
        request_id = str(uuid.uuid4())
        self.login("owner", admin=True)
        path = "/api/admin/accounts/consolidation-preparations"
        body = {
            "currentPassword": PASSWORD,
            "targetUsername": "viewer",
            "targetPassword": PASSWORD,
            "requestId": request_id,
        }
        self.assertEqual(
            self.client.post(path, json=body | {"targetPassword": "wrong"}).status_code,
            403,
        )
        response = self.client.post(path, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        operation = response.json()
        self.assertEqual(operation["state"], "preparing")
        self.assertEqual(operation["clientAction"], "none")
        self.assertFalse(operation["transferAvailable"])
        self.assertEqual(self.client.post(path, json=body).json(), operation)
        self.assertEqual(
            self.client.post(
                path, json=body | {"requestId": str(uuid.uuid4())}
            ).status_code,
            409,
        )
        cancel_path = path + "/" + operation["operationId"] + "/cancel"
        self.assertEqual(
            self.client.post(
                cancel_path, json={"currentPassword": "wrong"}
            ).status_code,
            403,
        )
        cancelled = self.client.post(cancel_path, json={"currentPassword": PASSWORD})
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["state"], "cancelled")
        self.assertEqual(
            self.client.post(cancel_path, json={"currentPassword": PASSWORD}).json(),
            cancelled.json(),
        )
        self.assertEqual(self.client.post(path, json=body).json(), cancelled.json())
        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")
        self.assertIsNotNone(account.authenticate_token(source_session))
        self.assertIsNotNone(account.authenticate_token(destination_session))
        self.assertEqual(
            self.db.read_execute(
                "SELECT user_id FROM offline_selections WHERE id='safe-selection'"
            ),
            [(viewer,)],
        )

    def test_preparation_expiry_requires_new_request_id(self):
        owner = self.ids["owner"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        token = account.create_session(owner)["token"]
        request_id = str(uuid.uuid4())
        created = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, request_id, token
        )
        self.db.execute(
            "UPDATE account_consolidation_preparations SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (created["operationId"],),
        )
        expired = Account(self.db).prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, request_id, token
        )
        self.assertEqual(expired["state"], "expired")
        replacement = Account(self.db).prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), token
        )
        self.assertNotEqual(replacement["operationId"], created["operationId"])
        self.assertEqual(replacement["state"], "preparing")

    def test_preparation_discovery_is_participant_scoped_and_non_authorizing(self):
        owner, viewer, manager = (
            self.ids["owner"],
            self.ids["viewer"],
            self.ids["manager"],
        )
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        owner_token = account.create_session(owner)["token"]
        viewer_token = account.create_session(viewer)["token"]
        manager_token = account.create_session(manager)["token"]
        operation = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), owner_token
        )
        path = "/api/account/consolidation-preparations"
        self.assertEqual(self.client.get(path).status_code, 401)
        for token in (owner_token, viewer_token):
            response = self.client.get(
                path, headers={"Authorization": "Bearer " + token}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["cache-control"], "no-store")
            entries = response.json()["preparations"]
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["operationId"], operation["operationId"])
            self.assertFalse(entries[0]["transferAvailable"])
            self.assertEqual(entries[0]["clientAction"], "none")
            self.assertNotIn("requestId", entries[0])
            self.assertNotIn("serverRecords", entries[0])
        self.assertEqual(
            self.client.get(
                path, headers={"Authorization": "Bearer " + manager_token}
            ).json()["preparations"],
            [],
        )
        account.cancel_legacy_consolidation(
            owner, PASSWORD, operation["operationId"], owner_token
        )
        self.assertEqual(
            self.client.get(
                path, headers={"Authorization": "Bearer " + viewer_token}
            ).json()["preparations"][0]["state"],
            "cancelled",
        )
        self.db.execute(
            "UPDATE offline_server SET instance_id='changed-server' WHERE id=1"
        )
        self.assertEqual(
            self.client.get(
                path, headers={"Authorization": "Bearer " + viewer_token}
            ).json()["preparations"],
            [],
        )
        account.revoke_user(viewer)
        self.assertEqual(
            self.client.get(
                path, headers={"Authorization": "Bearer " + viewer_token}
            ).status_code,
            401,
        )

    def test_observation_is_device_bound_idempotent_and_not_a_grant(self):
        owner, viewer, manager = (
            self.ids["owner"],
            self.ids["viewer"],
            self.ids["manager"],
        )
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        owner_session = account.create_session(owner, {"deviceId": "owner-device"})
        viewer_session = account.create_session(viewer, {"deviceId": "viewer-device"})
        manager_session = account.create_session(
            manager, {"deviceId": "manager-device"}
        )
        legacy_session = account.create_session(viewer)
        operation = account.prepare_legacy_consolidation(
            owner,
            PASSWORD,
            "viewer",
            PASSWORD,
            str(uuid.uuid4()),
            owner_session["token"],
        )
        path = (
            "/api/account/consolidation-preparations/"
            + operation["operationId"]
            + "/observe"
        )
        viewer_headers = {"Authorization": "Bearer " + viewer_session["token"]}
        self.assertEqual(
            self.client.post(
                path,
                json={"version": 1},
                headers={"Authorization": "Bearer " + manager_session["token"]},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                path,
                json={"version": 1},
                headers={"Authorization": "Bearer " + legacy_session["token"]},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                path, json={"version": 2}, headers=viewer_headers
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                path, json={"version": True}, headers=viewer_headers
            ).status_code,
            409,
        )
        owner_device = self.db.read_execute(
            "SELECT device_id FROM user_sessions WHERE id=?",
            (owner_session["sessionId"],),
        )[0][0]
        viewer_device = self.db.read_execute(
            "SELECT device_id FROM user_sessions WHERE id=?",
            (viewer_session["sessionId"],),
        )[0][0]
        self.db.execute(
            "UPDATE user_sessions SET device_id=? WHERE id=?",
            (owner_device, viewer_session["sessionId"]),
        )
        self.assertEqual(
            self.client.post(
                path, json={"version": 1}, headers=viewer_headers
            ).status_code,
            409,
        )
        self.db.execute(
            "UPDATE user_sessions SET device_id=? WHERE id=?",
            (viewer_device, viewer_session["sessionId"]),
        )
        self.db.execute(
            "UPDATE account_consolidation_preparations SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (operation["operationId"],),
        )
        self.assertEqual(
            self.client.post(
                path, json={"version": 1}, headers=viewer_headers
            ).status_code,
            404,
        )
        self.db.execute(
            "UPDATE account_consolidation_preparations SET expires_at=? WHERE id=?",
            (operation["expiresAt"], operation["operationId"]),
        )
        self.db.execute(
            "UPDATE offline_server SET instance_id='other-server' WHERE id=1"
        )
        self.assertEqual(
            self.client.post(
                path, json={"version": 1}, headers=viewer_headers
            ).status_code,
            404,
        )
        self.db.execute(
            "UPDATE offline_server SET instance_id=? WHERE id=1",
            (operation["serverInstanceId"],),
        )
        response = self.client.post(path, json={"version": 1}, headers=viewer_headers)
        self.assertEqual(response.status_code, 200, response.text)
        observed = response.json()
        self.assertTrue(observed["observed"])
        self.assertFalse(observed["transferAvailable"])
        self.assertEqual(observed["clientAction"], "none")
        self.assertNotIn("deviceId", observed)
        self.assertEqual(
            self.client.post(path, json={"version": 1}, headers=viewer_headers).json(),
            observed,
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_observations"
            ),
            [(1,)],
        )
        self.login("viewer")
        self.assertEqual(
            self.client.post(
                path, json={"version": 1}, headers={"Origin": "https://other.invalid"}
            ).status_code,
            403,
        )
        account.cancel_legacy_consolidation(
            owner, PASSWORD, operation["operationId"], owner_session["token"]
        )
        self.assertEqual(
            self.client.post(
                path, json={"version": 1}, headers=viewer_headers
            ).status_code,
            404,
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_observations"
            ),
            [(1,)],
        )
        account.revoke_user(viewer)
        self.assertEqual(
            self.client.post(
                path, json={"version": 1}, headers=viewer_headers
            ).status_code,
            401,
        )

    def test_observation_rejects_same_count_server_changes(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) "
            "VALUES('reviewed-selection',?,'root','movie','en','ready',CURRENT_TIMESTAMP)",
            (owner,),
        )
        account = Account(self.db)
        owner_token = account.create_session(owner, {"deviceId": "owner-device"})[
            "token"
        ]
        viewer_token = account.create_session(viewer, {"deviceId": "viewer-device"})[
            "token"
        ]
        preparation = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), owner_token
        )
        operation_id = preparation["operationId"]
        self.db.execute(
            "UPDATE offline_selections SET language='ja' WHERE id='reviewed-selection'"
        )
        response = self.client.post(
            f"/api/account/consolidation-preparations/{operation_id}/observe",
            headers={"Authorization": "Bearer " + viewer_token},
            json={"version": 1},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("Account transfer scope changed", response.json()["detail"])
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_observations WHERE preparation_id=?",
                (operation_id,),
            ),
            [(0,)],
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT user_id,language FROM offline_selections WHERE id='reviewed-selection'"
            ),
            [(owner, "ja")],
        )

    def test_observation_rejects_privacy_or_history_changes_for_either_participant(
        self,
    ):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        owner_session = account.create_session(owner, {"deviceId": "owner-device"})
        viewer_session = account.create_session(viewer, {"deviceId": "viewer-device"})
        for participant in (owner, viewer):
            for field in ("history_epoch", "privacy_epoch"):
                with self.subTest(participant=participant, field=field):
                    operation = account.prepare_legacy_consolidation(
                        owner,
                        PASSWORD,
                        "viewer",
                        PASSWORD,
                        str(uuid.uuid4()),
                        owner_session["token"],
                    )
                    self.db.execute(
                        f"INSERT INTO account_sync_epochs(user_id,{field}) VALUES(?,1) "
                        f"ON CONFLICT(user_id) DO UPDATE SET {field}={field}+1",
                        (participant,),
                    )
                    with self.assertRaisesRegex(ValueError, "privacy state changed"):
                        account.observe_consolidation_preparation(
                            viewer, viewer_session["token"], operation["operationId"], 1
                        )
                    account.cancel_legacy_consolidation(
                        owner,
                        PASSWORD,
                        operation["operationId"],
                        owner_session["token"],
                    )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_observations"
            ),
            [(0,)],
        )

    def test_observation_rejects_sync_sequence_changes_for_either_participant(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        owner_session = account.create_session(owner, {"deviceId": "owner-device"})
        viewer_session = account.create_session(viewer, {"deviceId": "viewer-device"})
        for participant in (owner, viewer):
            for mutation in ("insert", "update", "delete"):
                with self.subTest(participant=participant, mutation=mutation):
                    self.db.execute(
                        "DELETE FROM account_sync_devices WHERE user_id=?",
                        (participant,),
                    )
                    self.db.execute(
                        "INSERT INTO account_sync_devices(user_id,device_id,sequence) VALUES(?,'existing',2)",
                        (participant,),
                    )
                    operation = account.prepare_legacy_consolidation(
                        owner,
                        PASSWORD,
                        "viewer",
                        PASSWORD,
                        str(uuid.uuid4()),
                        owner_session["token"],
                    )
                    if mutation == "insert":
                        self.db.execute(
                            "INSERT INTO account_sync_devices(user_id,device_id,sequence) VALUES(?,'new',1)",
                            (participant,),
                        )
                    elif mutation == "update":
                        self.db.execute(
                            "UPDATE account_sync_devices SET sequence=3 WHERE user_id=? AND device_id='existing'",
                            (participant,),
                        )
                    else:
                        self.db.execute(
                            "DELETE FROM account_sync_devices WHERE user_id=? AND device_id='existing'",
                            (participant,),
                        )
                    with self.assertRaisesRegex(
                        ValueError, "synchronization state changed"
                    ):
                        account.observe_consolidation_preparation(
                            viewer, viewer_session["token"], operation["operationId"], 1
                        )
                    account.cancel_legacy_consolidation(
                        owner,
                        PASSWORD,
                        operation["operationId"],
                        owner_session["token"],
                    )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_observations"
            ),
            [(0,)],
        )

    def test_concurrent_device_observations_record_once(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        owner_token = account.create_session(owner, {"deviceId": "owner-device"})[
            "token"
        ]
        viewer_token = account.create_session(viewer, {"deviceId": "viewer-device"})[
            "token"
        ]
        operation = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), owner_token
        )

        def observe(_):
            return account.observe_consolidation_preparation(
                viewer, viewer_token, operation["operationId"], 1
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(observe, range(2)))
        self.assertEqual(results[0], results[1])
        self.assertFalse(results[0]["transferAvailable"])
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_observations"
            ),
            [(1,)],
        )

    def test_observation_racing_cancellation_never_authorizes_transfer(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        owner_token = account.create_session(owner, {"deviceId": "owner-device"})[
            "token"
        ]
        viewer_token = account.create_session(viewer, {"deviceId": "viewer-device"})[
            "token"
        ]
        operation = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), owner_token
        )
        barrier = Barrier(2, timeout=15)

        def observe():
            barrier.wait()
            try:
                return account.observe_consolidation_preparation(
                    viewer, viewer_token, operation["operationId"], 1
                )
            except KeyError:
                return None

        def cancel():
            barrier.wait()
            return account.cancel_legacy_consolidation(
                owner, PASSWORD, operation["operationId"], owner_token
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            observation, cancelled = executor.submit(observe), executor.submit(cancel)
            observation, cancelled = observation.result(), cancelled.result()
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertFalse(cancelled["transferAvailable"])
        if observation:
            self.assertFalse(observation["transferAvailable"])
            self.assertEqual(observation["clientAction"], "none")
        with self.assertRaises(KeyError):
            account.observe_consolidation_preparation(
                viewer, viewer_token, operation["operationId"], 1
            )

    def test_preparation_server_identity_change_rejects_old_request(self):
        owner = self.ids["owner"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        token = account.create_session(owner)["token"]
        request_id = str(uuid.uuid4())
        before = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, request_id, token
        )
        self.db.execute(
            "UPDATE offline_server SET instance_id='changed-server' WHERE id=1"
        )
        with self.assertRaisesRegex(ValueError, "Server identity changed"):
            account.prepare_legacy_consolidation(
                owner, PASSWORD, "viewer", PASSWORD, request_id, token
            )
        after = account.prepare_legacy_consolidation(
            owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), token
        )
        self.assertNotEqual(before["serverInstanceId"], after["serverInstanceId"])
        self.assertEqual(after["serverInstanceId"], "changed-server")

    def test_sync_snapshot_failure_rolls_back_preparation_and_preserves_accounts(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO account_sync_devices(user_id,device_id,sequence) VALUES(?,'existing',7)",
            (owner,),
        )
        account = Account(self.db)
        token = account.create_session(owner)["token"]
        self.db.execute(
            "CREATE TRIGGER fail_sync_snapshot BEFORE INSERT ON account_consolidation_sync_snapshots "
            "BEGIN SELECT RAISE(ABORT,'snapshot failure'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "snapshot failure"):
            account.prepare_legacy_consolidation(
                owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), token
            )
        for table in (
            "account_consolidation_preparations",
            "account_consolidation_epoch_snapshots",
            "account_consolidation_sync_snapshots",
        ):
            self.assertEqual(
                self.db.read_execute(f"SELECT COUNT(*) FROM {table}"), [(0,)]
            )
        self.assertEqual(
            self.db.read_execute(
                "SELECT sequence FROM account_sync_devices WHERE user_id=? AND device_id='existing'",
                (owner,),
            ),
            [(7,)],
        )
        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")
        self.assertIsNotNone(account.authenticate_token(token))

    def test_preparation_storage_failure_keeps_accounts_and_sessions(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        source_token = account.create_session(owner)["token"]
        destination_token = account.create_session(viewer)["token"]
        self.db.execute(
            "CREATE TRIGGER fail_preparation BEFORE INSERT ON account_consolidation_preparations BEGIN SELECT RAISE(ABORT,'simulated failure'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated failure"):
            account.prepare_legacy_consolidation(
                owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), source_token
            )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_preparations"
            ),
            [(0,)],
        )
        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")
        self.assertIsNotNone(account.authenticate_token(source_token))
        self.assertIsNotNone(account.authenticate_token(destination_token))

    def test_preparation_rejects_revoked_root_session(self):
        owner = self.ids["owner"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        self.login("owner", admin=True)
        Account(self.db).revoke_user(owner)
        response = self.client.post(
            "/api/admin/accounts/consolidation-preparations",
            json={
                "currentPassword": PASSWORD,
                "targetUsername": "viewer",
                "targetPassword": PASSWORD,
                "requestId": str(uuid.uuid4()),
            },
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_preparations"
            ),
            [(0,)],
        )

    def test_preparation_rechecks_session_revoked_after_credential_proof(self):
        owner = self.ids["owner"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        token = account.create_session(owner)["token"]
        read = account._row

        def revoke_after_destination_read(
            *, user_id=None, username=None, read_only=False
        ):
            row = read(user_id=user_id, username=username, read_only=read_only)
            if username == "viewer":
                account.revoke_user(owner)
            return row

        with (
            patch.object(account, "_row", side_effect=revoke_after_destination_read),
            self.assertRaisesRegex(PermissionError, "session is no longer valid"),
        ):
            account.prepare_legacy_consolidation(
                owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), token
            )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_preparations"
            ),
            [(0,)],
        )

    def test_preparation_rechecks_destination_password_inside_transaction(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        token = account.create_session(owner)["token"]
        read = account._row

        def change_after_read(*, user_id=None, username=None, read_only=False):
            row = read(user_id=user_id, username=username, read_only=read_only)
            if username == "viewer":
                self.db.execute(
                    "UPDATE users SET password='changed-after-proof' WHERE id=?",
                    (viewer,),
                )
            return row

        with (
            patch.object(account, "_row", side_effect=change_after_read),
            self.assertRaisesRegex(PermissionError, "destination account"),
        ):
            account.prepare_legacy_consolidation(
                owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), token
            )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_preparations"
            ),
            [(0,)],
        )
        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")

    def test_preparation_rechecks_source_password_inside_transaction(self):
        owner, viewer = self.ids["owner"], self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        token = account.create_session(owner)["token"]
        read = account._row

        def change_after_read(*, user_id=None, username=None, read_only=False):
            row = read(user_id=user_id, username=username, read_only=read_only)
            if username == "viewer":
                self.db.execute(
                    "UPDATE users SET password='changed-after-proof' WHERE id=?",
                    (owner,),
                )
            return row

        with (
            patch.object(account, "_row", side_effect=change_after_read),
            self.assertRaisesRegex(PermissionError, "Current password"),
        ):
            account.prepare_legacy_consolidation(
                owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), token
            )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_preparations"
            ),
            [(0,)],
        )
        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")

    def test_concurrent_preparations_allow_only_one_active_operation(self):
        owner = self.ids["owner"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        token = account.create_session(owner)["token"]
        proof = account._management_proof
        barrier = Barrier(2, timeout=15)

        def synchronized_proof(actor, password):
            result = proof(actor, password)
            barrier.wait()
            return result

        def prepare(_):
            try:
                return account.prepare_legacy_consolidation(
                    owner, PASSWORD, "viewer", PASSWORD, str(uuid.uuid4()), token
                )["state"]
            except ValueError:
                return "conflict"

        with (
            patch.object(account, "_management_proof", side_effect=synchronized_proof),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            results = list(executor.map(prepare, range(2)))
        self.assertCountEqual(results, ["preparing", "conflict"])
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM account_consolidation_preparations"
            ),
            [(1,)],
        )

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
        self.db.execute(
            "INSERT INTO account_preferences(user_id,locale) VALUES(?,'en')", (owner,)
        )
        self.db.execute(
            "INSERT INTO libraries(id,name,type,created_at,updated_at) "
            "VALUES('owner-library','Owner library','collection',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        self.db.execute(
            "INSERT INTO libraries(id,name,type,created_at,updated_at) "
            "VALUES('viewer-library','Viewer library','collection',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        self.db.execute(
            "INSERT INTO user_library_access(user_id,library_id,created_at) "
            "VALUES(?,'owner-library',CURRENT_TIMESTAMP)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO user_library_access(user_id,library_id,created_at) "
            "VALUES(?,'viewer-library',CURRENT_TIMESTAMP)",
            (viewer,),
        )
        self.db.execute(
            "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) "
            "VALUES('owner-selection',?,'owner-root','movie','en','ready',CURRENT_TIMESTAMP)",
            (owner,),
        )
        self.db.execute(
            "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) "
            "VALUES('viewer-selection',?,'viewer-root','movie','ja','ready',CURRENT_TIMESTAMP)",
            (viewer,),
        )
        self.db.execute(
            "INSERT INTO offline_selection_items(selection_id,entity_id,payload,ordinal) "
            "VALUES('owner-selection','owner-item','owner-payload',0)"
        )
        self.db.execute(
            "INSERT INTO offline_selection_items(selection_id,entity_id,payload,ordinal) "
            "VALUES('viewer-selection','viewer-item','viewer-payload',0)"
        )
        destination_session = Account(self.db).create_session(viewer)["token"]
        source_session = Account(self.db).create_session(owner)["token"]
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
            self.db.read_execute(
                "SELECT user_id,locale FROM account_preferences ORDER BY user_id"
            ),
            sorted([(owner, "en"), (viewer, "ja")]),
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT user_id,library_id FROM user_library_access ORDER BY user_id"
            ),
            sorted([(owner, "owner-library"), (viewer, "viewer-library")]),
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT id,user_id FROM offline_selections ORDER BY id"
            ),
            [("owner-selection", owner), ("viewer-selection", viewer)],
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT selection_id,entity_id,payload,ordinal "
                "FROM offline_selection_items ORDER BY selection_id"
            ),
            [
                ("owner-selection", "owner-item", "owner-payload", 0),
                ("viewer-selection", "viewer-item", "viewer-payload", 0),
            ],
        )
        self.assertIsNone(Account(self.db).authenticate_token(source_session))
        self.assertIsNone(Account(self.db).authenticate_token(destination_session))
        self.login("viewer")
        self.assertEqual(self.client.get("/api/admin/profile").json()["id"], viewer)

    def test_legacy_role_transfer_rejects_destination_credential_race(self):
        owner = self.ids["owner"]
        viewer = self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        source_session = account.create_session(owner)["token"]
        destination_session = account.create_session(viewer)["token"]
        get_row = account._row
        changed = False

        def change_destination_after_proof(
            *, user_id=None, username=None, read_only=False
        ):
            nonlocal changed
            row = get_row(user_id=user_id, username=username, read_only=read_only)
            if username == "viewer" and not changed:
                changed = True
                self.db.execute(
                    "UPDATE users SET password='credential-changed-after-proof' WHERE id=?",
                    (viewer,),
                )
            return row

        with (
            patch.object(account, "_row", side_effect=change_destination_after_proof),
            self.assertRaisesRegex(PermissionError, "destination account"),
        ):
            account.transfer_legacy_root(owner, PASSWORD, "viewer", PASSWORD)

        self.assertEqual(Account(self.db).role_for_user(owner), "root")
        self.assertEqual(Account(self.db).role_for_user(viewer), "member")
        self.assertIsNotNone(Account(self.db).authenticate_token(source_session))
        self.assertIsNotNone(Account(self.db).authenticate_token(destination_session))

    def test_legacy_role_transfer_rejects_source_credential_race(self):
        owner = self.ids["owner"]
        viewer = self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        source_session = account.create_session(owner)["token"]
        destination_session = account.create_session(viewer)["token"]
        get_row = account._row

        def change_source_after_proof(*, user_id=None, username=None, read_only=False):
            row = get_row(user_id=user_id, username=username, read_only=read_only)
            if username == "viewer":
                self.db.execute(
                    "UPDATE users SET password='credential-changed-after-proof' WHERE id=?",
                    (owner,),
                )
            return row

        with (
            patch.object(account, "_row", side_effect=change_source_after_proof),
            self.assertRaisesRegex(PermissionError, "Current password"),
        ):
            account.transfer_legacy_root(owner, PASSWORD, "viewer", PASSWORD)

        self.assertEqual(account.role_for_user(owner), "root")
        self.assertEqual(account.role_for_user(viewer), "member")
        self.assertIsNotNone(account.authenticate_token(source_session))
        self.assertIsNotNone(account.authenticate_token(destination_session))

    def test_concurrent_legacy_role_transfers_do_not_apply_twice(self):
        owner = self.ids["owner"]
        viewer = self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        source_session = account.create_session(owner)["token"]
        destination_session = account.create_session(viewer)["token"]
        original_proof = account._management_proof
        both_proved = Barrier(2, timeout=15)

        def synchronized_proof(actor_id, password):
            proof = original_proof(actor_id, password)
            both_proved.wait()
            return proof

        def transfer():
            try:
                return account.transfer_legacy_root(owner, PASSWORD, "viewer", PASSWORD)
            except PermissionError:
                return None

        with (
            patch.object(account, "_management_proof", side_effect=synchronized_proof),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            results = list(executor.map(lambda _: transfer(), range(2)))

        self.assertEqual(results.count("viewer"), 1)
        self.assertEqual(results.count(None), 1)
        self.assertEqual(account.role_for_user(owner), "member")
        self.assertEqual(account.role_for_user(viewer), "root")
        self.assertIsNone(account.authenticate_token(source_session))
        self.assertIsNone(account.authenticate_token(destination_session))

    def test_legacy_role_transfer_rolls_back_roles_and_sessions_on_storage_failure(
        self,
    ):
        owner = self.ids["owner"]
        viewer = self.ids["viewer"]
        self.db.execute(
            "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
            "VALUES('legacy-owner',?,0)",
            (owner,),
        )
        account = Account(self.db)
        source_session = account.create_session(owner)["token"]
        destination_session = account.create_session(viewer)["token"]
        self.db.execute(
            f"""CREATE TRIGGER fail_legacy_role_transfer BEFORE UPDATE OF role ON users
            WHEN OLD.id='{owner}' AND NEW.role='member'
            BEGIN SELECT RAISE(ABORT,'simulated ownership transfer interruption'); END"""
        )

        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "simulated ownership transfer interruption"
        ):
            account.transfer_legacy_root(owner, PASSWORD, "viewer", PASSWORD)

        self.assertEqual(Account(self.db).role_for_user(owner), "root")
        self.assertEqual(Account(self.db).role_for_user(viewer), "member")
        self.assertIsNotNone(Account(self.db).authenticate_token(source_session))
        self.assertIsNotNone(Account(self.db).authenticate_token(destination_session))
