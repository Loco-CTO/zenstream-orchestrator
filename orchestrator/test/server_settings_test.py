"""Exercise real 1.12.1 schema upgrades without opening a developer's installation."""

import asyncio
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alembic import command
from api.zenstream import application_routes as routes
from app import server_settings as settings
from app.config import Config, load_config
from app.metadata_plugins import PLUGINS, permitted, set_enabled
from app.models.admin import Admin
from app.models.metadata import MetadataCredentials, _fernet
from app.models.playback_settings import PlaybackSettings
from fastapi import HTTPException
from starlette.requests import Request


class ServerSettingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.baseline = (
            Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "legacy.db"
        )
        command.upgrade(Config._alembic(cls.baseline), "0076_syncplay_playback_rate")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "orchestrator.db"
        self.enterContext(
            patch.dict(
                os.environ, METADATA_PATH=str(self.root), SECRET_KEY="legacy-test-key"
            )
        )
        for key in (
            *settings.ENV.values(),
            "ZENSTREAM_EXPECTED_INSTANCE_ID",
            "ZENSTREAM_UTAITE_METADATA",
            "ZENSTREAM_NETEASE_LYRICS",
        ):
            os.environ.pop(key, None)
        self.enterContext(patch.object(Config, "_instance", None))
        self.enterContext(patch.object(settings, "_active", {}))
        self.addCleanup(self.close)

    def close(self):
        if Config._instance and hasattr(Config._instance, "instance_id"):
            Config._instance.database.close()
        Config._instance = None

    def start(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return load_config()

    def test_fresh_install_does_not_import_retired_provider_environment_flags(self):
        with patch.dict(
            os.environ, ZENSTREAM_NETEASE_LYRICS="1", ZENSTREAM_UTAITE_METADATA="1"
        ):
            db = self.start().database
        for provider in ("netease", "utaitedb", "deezer"):
            self.assertFalse(permitted(provider, db))
        self.assertTrue(permitted("local", db))

    def test_provider_migration_preserves_authorization_without_expanding_it(self):
        previous = self.root / "split-settings.db"
        command.upgrade(Config._alembic(previous), "0078_server_setup")
        for text, portrait, override, expected in (
            (False, False, None, False),
            (True, False, None, False),
            (False, True, None, False),
            (True, True, None, True),
            (True, True, "0", False),
        ):
            with self.subTest(text=text, portrait=portrait, override=override):
                self.path.write_bytes(previous.read_bytes())
                with contextlib.closing(sqlite3.connect(self.path)) as db, db:
                    db.execute(
                        "INSERT INTO metadata_settings VALUES(?,?,'now')",
                        (
                            "artist_artwork_provider_settings",
                            json.dumps({"utaitedb": portrait, "deezer": True}),
                        ),
                    )
                    db.executemany(
                        "INSERT INTO server_settings VALUES(?,?)",
                        [
                            ("utaiteMetadata", json.dumps(text)),
                            ("neteaseLyrics", "true"),
                        ],
                    )
                    db.execute(
                        "INSERT INTO metadata_settings VALUES('provider.enabled.musicbrainz','false','now')"
                    )
                with patch.dict(os.environ):
                    if override is not None:
                        os.environ["ZENSTREAM_UTAITE_METADATA"] = override
                        os.environ["ZENSTREAM_NETEASE_LYRICS"] = "0"
                    command.upgrade(
                        Config._alembic(self.path), "0079_provider_enablement"
                    )
                with contextlib.closing(sqlite3.connect(self.path)) as db:
                    values = dict(db.execute("SELECT key,value FROM metadata_settings"))
                    self.assertEqual(
                        values["provider.enabled.utaitedb"], json.dumps(expected)
                    )
                    self.assertEqual(values["provider.enabled.deezer"], "true")
                    self.assertEqual(values["provider.enabled.musicbrainz"], "false")
                    self.assertEqual(
                        values["provider.enabled.netease"], json.dumps(override is None)
                    )
                    self.assertEqual(
                        "provider.review.utaitedb" in values,
                        (text if override is None else False) != portrait,
                    )
                    self.assertNotIn("artist_artwork_provider_settings", values)
                    self.assertFalse(
                        db.execute(
                            "SELECT key FROM server_settings WHERE key IN ('utaiteMetadata','neteaseLyrics')"
                        ).fetchall()
                    )
                command.downgrade(Config._alembic(self.path), "0078_server_setup")
                with contextlib.closing(sqlite3.connect(self.path)) as db:
                    (stored,) = db.execute(
                        "SELECT value FROM metadata_settings WHERE key='artist_artwork_provider_settings'"
                    ).fetchone()
                    self.assertEqual(
                        json.loads(stored), {"deezer": True, "utaitedb": expected}
                    )
                    (text_setting,) = db.execute(
                        "SELECT value_json FROM server_settings WHERE key='utaiteMetadata'"
                    ).fetchone()
                    self.assertEqual(json.loads(text_setting), expected)
                self.path.unlink()

    def legacy(self):
        self.path.write_bytes(self.baseline.read_bytes())
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            encrypted = _fernet().encrypt(b'{"value":"provider-token"}').decode()
            db.execute(
                "INSERT INTO metadata_credentials VALUES('tmdb',?,'api_key',NULL,'now')",
                (encrypted,),
            )
            db.execute(
                "INSERT INTO admins VALUES('owner',?,1,0,'argon2id')",
                (Admin.hash_password("original"),),
            )
            db.execute(
                "INSERT INTO admin_sessions VALUES('owner','existing-hash','2099-01-01')"
            )
            db.execute(
                "INSERT INTO users(id,username,password) VALUES('u1','viewer','existing')"
            )
            db.execute(
                "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) VALUES('lib','Movies','movies','/media','now','now')"
            )
            db.execute(
                "INSERT INTO playback_settings(id,max_transcodes,max_transcodes_per_user,updated_at) VALUES(1,6,3,'now')"
            )
            db.executescript("""
                INSERT INTO library_entities(id,library_id,entity_type,relative_path,created_at,updated_at)
                    VALUES('movie','lib','movie','test.mkv','now','now');
                INSERT INTO entity_provider_ids(entity_id,provider,identifier_type,provider_id)
                    VALUES('movie','tmdb','movie','123');
                INSERT INTO user_item_state(user_id,entity_id,favorite,position_seconds,updated_at)
                    VALUES('u1','movie',1,123,'now');
                INSERT INTO libraries(id,name,type,directory,created_at,updated_at)
                    VALUES('music','Music','music','/music','now','now');
                INSERT INTO library_entities(id,library_id,entity_type,relative_path,created_at,updated_at)
                    VALUES('song','music','track','song.flac','now','now');
                INSERT INTO user_library_access(user_id,library_id,created_at)
                    VALUES('u1','music','now');
                INSERT INTO user_playlists(id,user_id,name,created_at,updated_at)
                    VALUES('list','u1','Saved','now','now');
                INSERT INTO user_playlist_items(id,playlist_id,entity_id,position,added_at)
                    VALUES('entry','list','song',0,'now');
            """)
            db.commit()
            return {
                table: db.execute(f"SELECT * FROM {table}").fetchall()
                for table in [
                    "offline_server",
                    "library_entities",
                    "entity_provider_ids",
                    "user_item_state",
                    "user_playlists",
                    "user_playlist_items",
                    "account_sync_fields",
                    "user_library_access",
                    "admins",
                    "admin_sessions",
                    "users",
                    "libraries",
                    "playback_settings",
                    "metadata_credentials",
                ]
            }

    def test_upgrade_preserves_rows_and_backups_and_imports_only_once(self):
        before = self.legacy()
        os.environ.update(
            ZENSTREAM_PUBLIC_WEB_URL="https://host.test/web/",
            MAX_TRANSCODES="2",
            ZENSTREAM_NETEASE_LYRICS="0",
            ZENSTREAM_UTAITE_METADATA="1",
        )
        config = self.start()
        for table, rows in before.items():
            if table in {"admins", "admin_sessions", "users"}:
                continue
            self.assertEqual(config.database.execute(f"SELECT * FROM {table}"), rows)
        self.assertEqual(
            config.database.execute(
                "SELECT id,username,password,disabled,password_scheme FROM users WHERE role='member'"
            ),
            before["users"],
        )
        self.assertEqual(
            config.database.execute(
                "SELECT username,password,disabled,password_scheme FROM users WHERE role='root'"
            ),
            [
                (name, password, disabled, scheme)
                for name, password, _, disabled, scheme in before["admins"]
            ],
        )
        self.assertFalse(
            config.database.execute(
                "SELECT name FROM sqlite_master WHERE name IN ('admins','admin_sessions')"
            )
        )
        self.assertEqual(config.instance_id, before["offline_server"][0][1])
        self.assertEqual(PlaybackSettings().get()["maxTranscodes"], 6)
        self.assertEqual(MetadataCredentials().get("tmdb")["value"], "provider-token")
        self.assertTrue(Admin("owner").login("original"))
        self.assertEqual(config.database.execute("PRAGMA integrity_check"), [("ok",)])
        self.assertFalse(config.database.execute("PRAGMA foreign_key_check"))
        self.close()
        for key in settings.ENV.values():
            os.environ.pop(key, None)
        config = self.start()
        self.assertEqual(settings.current("publicWebUrl"), "https://host.test/web")
        self.assertFalse(permitted("utaitedb", config.database))
        self.assertTrue(
            PLUGINS["utaitedb"].describe({"configured": True})[
                "requiresEnablementReview"
            ]
        )
        self.assertFalse(permitted("netease", config.database))
        set_enabled("utaitedb", True)
        self.assertTrue(permitted("utaitedb", config.database))
        self.assertFalse(
            PLUGINS["utaitedb"].describe({"configured": True})[
                "requiresEnablementReview"
            ]
        )
        self.assertEqual(config.instance_id, before["offline_server"][0][1])
        (backup,) = (self.root / "backups").glob("*.db")
        with contextlib.closing(sqlite3.connect(backup)) as db:
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0],
                "0076_syncplay_playback_rate",
            )
            self.assertEqual(
                db.execute("SELECT * FROM metadata_credentials").fetchall(),
                before["metadata_credentials"],
            )

    def test_bad_secret_stops_before_upgrade(self):
        self.legacy()
        os.environ["SECRET_KEY"] = "wrong-key"
        with self.assertRaisesRegex(RuntimeError, "SECRET_KEY"):
            self.start()
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0],
                "0076_syncplay_playback_rate",
            )
        self.assertFalse((self.root / "backups").exists())

    def test_missing_mount_or_changed_identity_does_not_bootstrap(self):
        os.environ["ZENSTREAM_EXPECTED_INSTANCE_ID"] = "expected"
        with self.assertRaisesRegex(RuntimeError, "Missing server database"):
            self.start()
        self.assertFalse(self.path.exists())
        self.legacy()
        with self.assertRaisesRegex(RuntimeError, "identity mismatch"):
            self.start()

    def test_unrecognized_database_stays_in_place(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE precious(value)")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "Unrecognized"):
            self.start()
        self.assertEqual(before, self.path.read_bytes())

    def test_metadata_timeouts_preserve_explicit_environment_and_apply_on_restart(self):
        from app.providers import ProviderClient

        db = self.start().database
        with patch.dict(os.environ, METADATA_PROVIDER_TIMEOUT_SECONDS="31"):
            settings.initialize(db)
            snapshot = settings.settings(db)
            self.assertFalse(
                snapshot["settings"]["metadataProviderTimeout"]["editable"]
            )
            self.assertEqual(ProviderClient().timeout, 31)
        with patch.dict(os.environ, METADATA_PROVIDER_TIMEOUT_SECONDS=""):
            settings.initialize(db)
            self.assertEqual(ProviderClient().timeout, 31)
            change = settings.SettingsChange(
                revision=0,
                settings={"metadataProviderTimeout": 12.5, "metadataImageTimeout": 17},
            )
            snapshot = settings.settings(db, change, "owner")
            self.assertTrue(
                snapshot["settings"]["metadataProviderTimeout"]["restartRequired"]
            )
            self.assertEqual(ProviderClient().timeout, 31)
            settings.initialize(db)
            self.assertEqual(ProviderClient().timeout, 12.5)
            self.assertEqual(settings.current("metadataImageTimeout"), 17)

    def test_live_playback_timeout(self):
        from app.playback import PlaybackManager

        db = self.start().database
        timeout = PlaybackManager._idle_timeout_seconds
        change = settings.SettingsChange(
            revision=0, settings={"playbackIdleSeconds": 60.5}
        )
        settings.settings(db, change, preview=True)
        self.assertEqual(timeout(), 45)
        settings.settings(db, change, "owner")
        self.assertEqual(timeout(), 60.5)
        with patch.dict(os.environ, PLAYBACK_SESSION_IDLE_TIMEOUT_SECONDS="10"):
            self.assertEqual(timeout(), 15)
            self.assertFalse(
                settings.settings(db)["settings"]["playbackIdleSeconds"]["editable"]
            )
        with self.assertRaises(ValueError):
            settings.settings(
                db,
                settings.SettingsChange(
                    revision=1, settings={"playbackIdleSeconds": 3601}
                ),
                "owner",
            )
        self.assertEqual(timeout(), 60.5)

    def test_atomic_updates_restart_and_overrides(self):
        config = self.start()
        db = config.database
        change = settings.SettingsChange(
            revision=0,
            settings={
                "publicWebUrl": "https://web.test",
                "corsOrigins": ["https://web.test"],
            },
        )
        preview = settings.settings(db, change, preview=True)
        self.assertEqual(preview["revision"], 0)
        result = settings.settings(db, change, "owner")
        self.assertEqual(result["revision"], 1)
        self.assertTrue(result["settings"]["publicWebUrl"]["restartRequired"])
        self.assertEqual(settings.current("publicWebUrl"), "")
        with self.assertRaises(settings.Conflict):
            settings.settings(db, change, "owner")
        for key, value in [
            ("SECRET_KEY", "secret"),
            ("corsOrigins", ["*"]),
            ("publicWebUrl", "https://user:password@test"),
            ("utaiteMetadata", "true"),
        ]:
            with self.assertRaises(ValueError):
                settings.settings(
                    db,
                    settings.SettingsChange(revision=1, settings={key: value}),
                    "owner",
                )
        self.assertEqual(settings.settings(db), result)
        self.close()
        db = self.start().database
        self.assertEqual(
            asyncio.run(routes.public_web_url()), {"publicWebUrl": "https://web.test"}
        )
        self.assertFalse(
            settings.settings(db)["settings"]["publicWebUrl"]["restartRequired"]
        )
        with patch.dict(os.environ, ZENSTREAM_PUBLIC_WEB_URL="https://override.test"):
            self.assertFalse(
                settings.settings(db)["settings"]["publicWebUrl"]["editable"]
            )
            with self.assertRaises(ValueError):
                settings.settings(
                    db,
                    settings.SettingsChange(revision=1, settings={"publicWebUrl": ""}),
                    "owner",
                )
        self.assertEqual(settings.current("publicWebUrl"), "https://web.test")

    def test_root_only_and_cross_site_protection(self):
        self.legacy()
        self.start()
        token = Admin("owner").login("original")

        def request(origin, credential):
            return Request(
                {
                    "type": "http",
                    "scheme": "https",
                    "method": "PATCH",
                    "path": "/api/admin/settings",
                    "headers": [
                        (b"host", b"host.test"),
                        (b"origin", origin),
                        (b"cookie", f"__Host-zenstream-session={credential}".encode()),
                    ],
                }
            )

        change = settings.SettingsChange(
            revision=0, settings={"playbackIdleSeconds": 90.0}
        )
        for origin, credential in [
            (b"https://wrong.test", token),
            (b"https://host.test", "wrong"),
        ]:
            with self.assertRaises(HTTPException):
                asyncio.run(
                    routes.change_server_settings(
                        request(origin, credential), change, "owner", credential
                    )
                )
        result = asyncio.run(
            routes.change_server_settings(
                request(b"https://host.test", token), change, "owner", token
            )
        )
        self.assertEqual(result["revision"], 1)
        self.assertNotIn("provider-token", json.dumps(result))
        self.assertNotIn("legacy-test-key", json.dumps(result))

    def test_interrupted_upgrade_reuses_existing_identity(self):
        before = self.legacy()
        with (
            patch.object(
                settings, "initialize", side_effect=RuntimeError("interrupted")
            ),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            self.start()
        config = self.start()
        self.assertEqual(config.instance_id, before["offline_server"][0][1])
        self.assertEqual(len(list((self.root / "backups").glob("*.db"))), 1)
        self.close()
        (self.root / ".zenstream-instance").write_text("different", encoding="utf8")
        with self.assertRaisesRegex(RuntimeError, "identity mismatch"):
            self.start()

    def test_missing_secret_never_creates_database(self):
        os.environ.pop("SECRET_KEY")
        with self.assertRaisesRegex(RuntimeError, "SECRET_KEY"):
            self.start()
        self.assertFalse(self.path.exists())

    def test_missing_admin_does_not_issue_new_credentials(self):
        self.legacy()
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM admins")
            db.commit()
        with self.assertRaisesRegex(RuntimeError, "no administrator"):
            self.start()

    def test_backup_failure_stops_before_migration(self):
        before = self.legacy()
        with (
            patch("app.installation._backup", side_effect=OSError("no space")),
            self.assertRaisesRegex(OSError, "no space"),
        ):
            self.start()
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0],
                "0076_syncplay_playback_rate",
            )
            self.assertEqual(
                db.execute("SELECT * FROM offline_server").fetchall(),
                before["offline_server"],
            )

    def test_non_root_administrator_cannot_read_settings(self):
        self.legacy()
        db = self.start().database
        db.execute(
            "INSERT INTO users(id,username,password,password_scheme,role) "
            "VALUES('fixture-operator','operator',?,'argon2id','admin')",
            (Admin.hash_password("fixture-operator-password"),),
        )
        token = Admin("operator").login("fixture-operator-password")
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "https",
                "path": "/api/admin/settings",
                "headers": [(b"cookie", f"__Host-zenstream-session={token}".encode())],
            }
        )
        with self.assertRaises(HTTPException) as rejected:
            asyncio.run(routes.read_server_settings(request, "owner", token))
        self.assertEqual(rejected.exception.status_code, 403)
