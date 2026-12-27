import hashlib
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from app import setup
from app.database import DatabaseHandler
from app.installation import preflight
from app.models.account import Account
from argon2 import PasswordHasher
from sqlalchemy.exc import IntegrityError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = "0079_provider_enablement"
UNIFIED = "0080_unified_accounts"
PASSWORD = "local-migration-fixture"
HASHER = PasswordHasher(time_cost=2, memory_cost=1024, parallelism=1)
# Precomputed legacy argon2id-sha256 record for the public fixture password.
LEGACY_PASSWORD_RECORD = (
    "$argon2id$v=19$m=1024,t=2,p=1$r8HPd1zFU8svlLUHC0hU4w"
    "$pxLevd71iDSU1bZxqy7cJLHu6ZPo7AgEEdIB6GmSzu0"
)


class UnifiedAccountMigrationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name, "migration.db")
        self.config = Config(str(PROJECT_ROOT / "alembic.ini"))
        self.config.set_main_option(
            "script_location", (PROJECT_ROOT / "migrations").as_posix()
        )
        self.config.set_main_option(
            "sqlalchemy.url", f"sqlite:///{self.path.as_posix()}"
        )

    def connection(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("PRAGMA foreign_keys=ON")
        return closing(connection)

    @staticmethod
    def legacy_admin(connection, username, *, is_root=False, password=None, **fields):
        connection.execute(
            "INSERT INTO admins(username,password,password_scheme,is_root,disabled) "
            "VALUES(?,?,?,?,?)",
            (
                username,
                password if password is not None else HASHER.hash(PASSWORD),
                fields.get("scheme", "argon2id"),
                int(is_root),
                int(fields.get("disabled", False)),
            ),
        )

    @staticmethod
    def supports_role(connection):
        return "role" in {
            name for _, name, *_ in connection.execute("PRAGMA table_info(users)")
        }

    def test_fresh_schema_keeps_setup_unclaimed(self):
        self.config.attributes["fresh_installation"] = True
        command.upgrade(self.config, UNIFIED)
        with self.connection() as connection:
            self.assertEqual(
                connection.execute("SELECT state FROM server_setup").fetchone(),
                ("unclaimed",),
            )
            self.assertEqual(
                connection.execute("SELECT username FROM users").fetchall(), []
            )
            self.assertTrue(self.supports_role(connection))

    def test_preparation_migration_downgrade_preserves_accounts_and_offline_ownership(
        self,
    ):
        self.config.attributes["fresh_installation"] = True
        command.upgrade(self.config, UNIFIED)
        with self.connection() as connection, connection:
            connection.execute(
                "INSERT INTO users(id,username,password,password_scheme) VALUES('member','member',?,'argon2id')",
                (HASHER.hash(PASSWORD),),
            )
            connection.execute(
                "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) VALUES('selection','member','root','movie','en','ready',CURRENT_TIMESTAMP)"
            )
            connection.execute(
                "INSERT INTO account_sync_devices(user_id,device_id,sequence) VALUES('member','device',7)"
            )
        command.upgrade(self.config, "0081_consolidation_prepare")
        with self.connection() as connection, connection:
            connection.execute(
                "INSERT INTO account_consolidation_preparations(id,request_id,server_id,source_id,destination_id,created_at,expires_at) VALUES('operation','request','server','root','member','2026','2027')"
            )
            connection.execute(
                "INSERT INTO account_consolidation_observations(preparation_id,participant_id,device_id,observed_at) VALUES('operation','member','device','2026')"
            )
            connection.execute(
                "INSERT INTO account_consolidation_sync_snapshots(preparation_id,participant_id,device_id,sequence) VALUES('operation','member','device',7)"
            )
        command.downgrade(self.config, UNIFIED)
        with self.connection() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT id,username FROM users WHERE id='member'"
                ).fetchall(),
                [("member", "member")],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT id,user_id FROM offline_selections"
                ).fetchall(),
                [("selection", "member")],
            )
            self.assertFalse(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='account_consolidation_preparations'"
                ).fetchone()
            )
            self.assertFalse(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='account_consolidation_observations'"
                ).fetchone()
            )
            self.assertFalse(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='account_consolidation_sync_snapshots'"
                ).fetchone()
            )
            self.assertEqual(
                connection.execute(
                    "SELECT user_id,device_id,sequence FROM account_sync_devices"
                ).fetchall(),
                [("member", "device", 7)],
            )

    def test_subtitle_permissions_upgrade_is_default_disabled_and_downgrade_preserves_user(
        self,
    ):
        self.config.attributes["fresh_installation"] = True
        command.upgrade(self.config, UNIFIED)
        with self.connection() as connection, connection:
            connection.execute(
                "INSERT INTO users(id,username,password,password_scheme) VALUES('member','member',?,'argon2id')",
                (HASHER.hash(PASSWORD),),
            )
        command.upgrade(self.config, "0081_subtitle_permissions")
        with self.connection() as connection, connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM user_subtitle_permissions"
                ).fetchone(),
                (0,),
            )
            connection.execute(
                "INSERT INTO user_subtitle_permissions(user_id) VALUES('member')"
            )
            self.assertEqual(
                connection.execute(
                    "SELECT allow_upload,allow_replacement FROM user_subtitle_permissions WHERE user_id='member'"
                ).fetchone(),
                (0, 0),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE user_subtitle_permissions SET allow_replacement=1 WHERE user_id='member'"
                )
        command.downgrade(self.config, UNIFIED)
        with self.connection() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT username FROM users WHERE id='member'"
                ).fetchone(),
                ("member",),
            )

    def test_setup_claim_creates_one_media_capable_root_principal(self):
        self.config.attributes["fresh_installation"] = True
        command.upgrade(self.config, UNIFIED)
        db = DatabaseHandler("sqlite", {}, str(self.path))
        self.addCleanup(db.close)
        setup.initialize(db)
        claim = setup.Claim(
            code=self.path.with_name(".zenstream-setup-code").read_text().strip(),
            username="new-owner",
            password=PASSWORD,
        )
        self.assertEqual(setup.claim(db, claim), "new-owner")
        rows = db.read_execute("SELECT id,username,role FROM users")
        user_id = rows[0][0]
        self.assertEqual(rows, [(user_id, "new-owner", "root")])
        self.assertEqual(setup.status(db)["state"], "configuring")
        with patch("app.models.account.Config") as config:
            config.return_value.database = db
            self.assertEqual(
                Account().authenticate_password("new-owner", PASSWORD)["id"], user_id
            )
        with self.assertRaises(setup.SetupConflict):
            setup.claim(db, claim)
        db.execute(
            "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
            "VALUES('first-library','First library','movies',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
            (str(self.path.parent),),
        )
        self.assertEqual(setup.progress(db, "complete", "new-owner")["state"], "ready")
        self.assertEqual(
            db.read_execute("SELECT user_id,library_id FROM user_library_access"),
            [(user_id, "first-library")],
        )
        self.assertEqual(
            db.read_execute(
                "SELECT key,value FROM metadata_settings WHERE key IN "
                "('provider.enabled.musicbrainz','provider.enabled.coverartarchive') "
                "ORDER BY key"
            ),
            [
                ("provider.enabled.coverartarchive", "false"),
                ("provider.enabled.musicbrainz", "false"),
            ],
        )

    def test_migration_keeps_media_data_and_separate_identities(self):
        command.upgrade(self.config, PREVIOUS)
        media_hash = HASHER.hash(PASSWORD)
        media_session = "existing-fixture-media-token"
        media_session_hash = hashlib.sha256(media_session.encode()).hexdigest()
        with self.connection() as connection, connection:
            connection.execute(
                "INSERT INTO users(id,username,password,password_scheme) "
                "VALUES('existing-media','owner',?,'argon2id')",
                (media_hash,),
            )
            connection.execute(
                "INSERT INTO user_sessions(id,user_id,token_hash,expires_at,"
                "created_at,last_seen_at,access_expires_at) "
                "VALUES('existing-session','existing-media',?,'2099-01-01',"
                "'2026-01-01','2026-01-01','2099-01-01')",
                (media_session_hash,),
            )
            connection.execute(
                "INSERT INTO libraries(id,name,type,created_at,updated_at) "
                "VALUES('fixture-library','Fixture','collection',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            connection.execute(
                "INSERT INTO user_library_access(user_id,library_id,created_at) "
                "VALUES('existing-media','fixture-library',CURRENT_TIMESTAMP)"
            )
            connection.execute(
                "INSERT INTO account_preferences(user_id,locale) VALUES('existing-media','ja')"
            )
            connection.execute(
                "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) "
                "VALUES('existing-selection','existing-media','movie-root','movie','ja','ready',CURRENT_TIMESTAMP)"
            )
            connection.execute(
                "INSERT INTO offline_selection_items(selection_id,entity_id,payload,ordinal) "
                "VALUES('existing-selection','movie-entity','{\"edition\":\"hd\"}',0)"
            )
            connection.execute(
                "INSERT INTO offline_assets(id,entity_id,request_json,state,result_json,created_ms,updated_ms) "
                "VALUES('existing-asset','movie-entity','{}','ready','{\"cacheKey\":\"preserved\"}',1,1)"
            )
            connection.execute(
                "INSERT INTO offline_asset_reservations(asset_id,selection_id,user_id,expires_ms) "
                "VALUES('existing-asset','existing-selection','existing-media',9999999999999)"
            )
            self.legacy_admin(
                connection,
                "owner",
                is_root=True,
                password=LEGACY_PASSWORD_RECORD,
                scheme="argon2id-sha256",
            )
            self.legacy_admin(connection, "owner-admin", disabled=True)
            self.legacy_admin(connection, "invalid-credential", password="unsupported")
            connection.execute(
                "INSERT INTO admin_sessions(username,token_hash,expires_at) "
                "VALUES('owner','old-admin-token-hash','2099-01-01')"
            )
            connection.execute(
                "INSERT OR REPLACE INTO metadata_settings(key,value,updated_at) "
                "VALUES('provider.enabled.deezer','false',CURRENT_TIMESTAMP)"
            )
            instance = connection.execute(
                "SELECT instance_id FROM offline_server"
            ).fetchone()

        command.upgrade(self.config, UNIFIED)
        command.upgrade(self.config, UNIFIED)
        with self.connection() as connection:
            users = connection.execute(
                "SELECT id,username,password,password_scheme,role,disabled FROM users"
            ).fetchall()
            by_name = {row[1]: row for row in users}
            self.assertEqual(
                set(by_name),
                {"owner", "owner-admin", "owner-admin-2", "invalid-credential"},
            )
            self.assertEqual(
                by_name["owner"],
                ("existing-media", "owner", media_hash, "argon2id", "member", 0),
            )
            migrated = by_name["owner-admin-2"]
            self.assertNotEqual(migrated[0], "existing-media")
            self.assertEqual(
                migrated[2:], (LEGACY_PASSWORD_RECORD, "argon2id-sha256", "root", 0)
            )
            self.assertEqual(by_name["owner-admin"][4:], ("admin", 1))
            self.assertEqual(by_name["invalid-credential"][4:], ("admin", 1))
            self.assertEqual(
                connection.execute(
                    "SELECT username,user_id,requires_password_reset FROM legacy_admin_identities "
                    "WHERE username IN ('owner','invalid-credential') ORDER BY username"
                ).fetchall(),
                [
                    ("invalid-credential", by_name["invalid-credential"][0], 1),
                    ("owner", migrated[0], 0),
                ],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT id,user_id,token_hash FROM user_sessions"
                ).fetchall(),
                [("existing-session", "existing-media", media_session_hash)],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT user_id,library_id FROM user_library_access"
                ).fetchall(),
                [("existing-media", "fixture-library")],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT user_id,locale FROM account_preferences"
                ).fetchall(),
                [("existing-media", "ja")],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT id,user_id,root_id,root_type,language,state "
                    "FROM offline_selections"
                ).fetchall(),
                [
                    (
                        "existing-selection",
                        "existing-media",
                        "movie-root",
                        "movie",
                        "ja",
                        "ready",
                    )
                ],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT selection_id,entity_id,payload,ordinal "
                    "FROM offline_selection_items"
                ).fetchall(),
                [("existing-selection", "movie-entity", '{"edition":"hd"}', 0)],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT asset_id,selection_id,user_id,expires_ms "
                    "FROM offline_asset_reservations"
                ).fetchall(),
                [
                    (
                        "existing-asset",
                        "existing-selection",
                        "existing-media",
                        9999999999999,
                    )
                ],
            )
            self.assertEqual(
                connection.execute("SELECT instance_id FROM offline_server").fetchone(),
                instance,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT value FROM metadata_settings WHERE key='provider.enabled.deezer'"
                ).fetchone(),
                ("false",),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT name FROM sqlite_master WHERE name IN ('admins','admin_sessions')"
                ).fetchall(),
                [],
            )
            self.assertEqual(
                connection.execute("PRAGMA foreign_key_check").fetchall(), []
            )
        db = DatabaseHandler("sqlite", {}, str(self.path))
        self.addCleanup(db.close)
        with patch("app.models.account.Config") as config:
            config.return_value.database = db
            account = Account()
            self.assertEqual(
                account.authenticate_token(media_session)["id"], "existing-media"
            )
            self.assertEqual(
                account.authenticate_password("owner-admin-2", PASSWORD)["id"],
                migrated[0],
            )
        self.assertEqual(
            db.read_execute(
                "SELECT password_scheme FROM users WHERE id=?", (migrated[0],)
            ),
            [("argon2id",)],
        )

    def test_interrupted_migration_rolls_back_and_can_retry(self):
        command.upgrade(self.config, PREVIOUS)
        with self.connection() as connection, connection:
            self.legacy_admin(connection, "owner", is_root=True)
            connection.execute(
                """CREATE TRIGGER fail_account_migration BEFORE INSERT ON users
                WHEN NEW.username='owner'
                BEGIN SELECT RAISE(ABORT,'simulated interruption'); END"""
            )
        with self.assertRaisesRegex(IntegrityError, "simulated interruption"):
            command.upgrade(self.config, UNIFIED)
        with self.connection() as connection, connection:
            self.assertFalse(self.supports_role(connection))
            self.assertEqual(
                connection.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone(),
                (PREVIOUS,),
            )
            self.assertEqual(
                connection.execute("SELECT username FROM admins").fetchall(),
                [("owner",)],
            )
            self.assertFalse(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='legacy_admin_identities'"
                ).fetchone()
            )
            connection.execute("DROP TRIGGER fail_account_migration")
        command.upgrade(self.config, UNIFIED)
        with self.connection() as connection:
            self.assertEqual(
                connection.execute("SELECT username,role FROM users").fetchall(),
                [("owner", "root")],
            )

    def test_unusable_root_fails_before_cutover_and_backup_can_restore(self):
        command.upgrade(self.config, PREVIOUS)
        backup_path = self.path.with_name("pre-upgrade.db")
        with self.connection() as connection, connection:
            self.legacy_admin(
                connection, "owner", is_root=True, password="incompatible"
            )
        with (
            self.connection() as connection,
            closing(sqlite3.connect(backup_path)) as backup,
        ):
            connection.backup(backup)
        with self.assertRaisesRegex(RuntimeError, "No enabled root administrator"):
            command.upgrade(self.config, UNIFIED)
        with self.connection() as connection, connection:
            self.assertFalse(self.supports_role(connection))
            connection.execute(
                "UPDATE admins SET password=? WHERE username='owner'",
                (HASHER.hash(PASSWORD),),
            )
        command.upgrade(self.config, UNIFIED)
        with self.assertRaisesRegex(
            RuntimeError, "Restore the pre-upgrade database backup"
        ):
            command.downgrade(self.config, PREVIOUS)
        with (
            self.connection() as target,
            closing(sqlite3.connect(backup_path)) as backup,
        ):
            backup.backup(target)
        with self.connection() as restored:
            self.assertFalse(self.supports_role(restored))
            self.assertEqual(
                restored.execute("SELECT username,password FROM admins").fetchall(),
                [("owner", "incompatible")],
            )

    def test_startup_backup_preserves_offline_download_ownership_and_can_restore(self):
        command.upgrade(self.config, PREVIOUS)
        with self.connection() as connection, connection:
            connection.execute(
                "INSERT INTO users(id,username,password,password_scheme) "
                "VALUES('existing-media','member',?,'argon2id')",
                (HASHER.hash(PASSWORD),),
            )
            connection.execute(
                "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) "
                "VALUES('recoverable-selection','existing-media','movie-root','movie','en','ready',CURRENT_TIMESTAMP)"
            )
            connection.execute(
                "INSERT INTO offline_selection_items(selection_id,entity_id,payload,ordinal) "
                "VALUES('recoverable-selection','movie-entity','{\"variant\":\"1080p\"}',0)"
            )
            self.legacy_admin(connection, "owner", is_root=True)

        scripts = ScriptDirectory.from_config(self.config)
        identity = preflight(self.path, "sqlalchemy-metadata-v2", scripts)
        backups = list(
            (self.path.parent / "backups").glob("before-server-settings-*.db")
        )
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(
                backup.execute("PRAGMA integrity_check").fetchall(), [("ok",)]
            )
            self.assertFalse(self.supports_role(backup))
            self.assertEqual(
                backup.execute(
                    "SELECT user_id,id,root_id FROM offline_selections"
                ).fetchall(),
                [("existing-media", "recoverable-selection", "movie-root")],
            )
            self.assertEqual(
                backup.execute(
                    "SELECT selection_id,entity_id,payload,ordinal "
                    "FROM offline_selection_items"
                ).fetchall(),
                [
                    (
                        "recoverable-selection",
                        "movie-entity",
                        '{"variant":"1080p"}',
                        0,
                    )
                ],
            )
            backup_identity = backup.execute(
                "SELECT instance_id FROM offline_server WHERE id=1"
            ).fetchone()[0]
        self.assertEqual(identity, backup_identity)

        command.upgrade(self.config, UNIFIED)
        with self.assertRaisesRegex(
            RuntimeError, "Restore the pre-upgrade database backup"
        ):
            command.downgrade(self.config, PREVIOUS)
        with (
            self.connection() as target,
            closing(sqlite3.connect(backups[0])) as backup,
        ):
            backup.backup(target)
        with self.connection() as restored:
            self.assertFalse(self.supports_role(restored))
            self.assertEqual(
                restored.execute(
                    "SELECT user_id,id FROM offline_selections"
                ).fetchall(),
                [("existing-media", "recoverable-selection")],
            )
            self.assertEqual(
                restored.execute(
                    "SELECT selection_id,entity_id,payload FROM offline_selection_items"
                ).fetchall(),
                [
                    (
                        "recoverable-selection",
                        "movie-entity",
                        '{"variant":"1080p"}',
                    )
                ],
            )

    def test_disable_and_demotion_race_cannot_remove_last_root(self):
        command.upgrade(self.config, PREVIOUS)
        with self.connection() as connection, connection:
            self.legacy_admin(connection, "first", is_root=True)
            self.legacy_admin(connection, "second", is_root=True)
        command.upgrade(self.config, UNIFIED)
        start = threading.Barrier(2)

        def mutate(sql):
            with self.connection() as connection:
                start.wait(timeout=10)
                try:
                    with connection:
                        connection.execute(sql)
                except sqlite3.IntegrityError as error:
                    return str(error)
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    mutate,
                    (
                        "UPDATE users SET disabled=1 WHERE username='first'",
                        "UPDATE users SET role='member' WHERE username='second'",
                    ),
                )
            )
        self.assertCountEqual(
            results, [None, "Keep at least one enabled root administrator."]
        )
        with self.connection() as connection, connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM users WHERE role='root' AND disabled=0"
                ).fetchone(),
                (1,),
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Keep at least one"):
                connection.execute("DELETE FROM users WHERE role='root' AND disabled=0")
