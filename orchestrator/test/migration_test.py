import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from app.database import DatabaseHandler
from app.models.account import Account
from app.passwords import password_hasher, verify_password

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class PersistenceMigrationTest(unittest.TestCase):
    @staticmethod
    def _config(database_path: Path) -> Config:
        config = Config(str(PROJECT_ROOT / "alembic.ini"))
        config.set_main_option(
            "script_location", (PROJECT_ROOT / "migrations").as_posix()
        )
        config.set_main_option(
            "sqlalchemy.url", f"sqlite:///{database_path.as_posix()}"
        )
        return config

    def test_legacy_password_migration_preserves_sign_in_and_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            previous_revision = "0071_watcher_move_groups"
            command.upgrade(config, previous_revision)

            legacy_password = "legacy-fixture-pässword"
            # Digest stored by pre-migration releases for the fixture above.
            legacy_digest = (
                "e6befb6cc68588d1ec5c0139aec58286b05935e477c76285fb4a553d510b778a"
            )
            modern_hash = password_hasher.hash("modern-fixture-password")
            db = DatabaseHandler("sqlite", {}, str(database_path))
            try:
                db.execute(
                    "INSERT INTO admins(username,password,is_root) VALUES('old-admin',?,1)",
                    (legacy_digest,),
                )
                old_admin_session = "synthetic-existing-admin-session"
                db.execute(
                    "INSERT INTO admin_sessions(username,token_hash,expires_at) "
                    "VALUES('old-admin',?,'9999-01-01T00:00:00+00:00')",
                    (hashlib.sha256(old_admin_session.encode()).hexdigest(),),
                )
                db.execute(
                    "INSERT INTO users(id,username,password,password_scheme) "
                    "VALUES('u1','old-user',?,'')",
                    (legacy_digest,),
                )
                db.execute(
                    "INSERT INTO users(id,username,password,password_scheme) "
                    "VALUES('u2','modern-user',?,'argon2id')",
                    (modern_hash,),
                )
                with patch("app.models.account.Config") as account_config:
                    account_config.return_value.database = db
                    account = Account()
                    old_user_session = account.create_session("u1")["token"]

                    self.assertIsNone(
                        account.authenticate_password("old-user", legacy_password)
                    )
                    command.upgrade(config, "0072_legacy_password_hashes")

                    wrapped_admin = db.execute(
                        "SELECT password,password_scheme,is_root FROM admins WHERE username='old-admin'"
                    )[0]
                    wrapped_user = db.execute(
                        "SELECT password,password_scheme FROM users WHERE id='u1'"
                    )[0]
                    self.assertEqual(wrapped_admin[1:], ("argon2id-sha256", 1))
                    self.assertEqual(wrapped_user[1], "argon2id-sha256")
                    self.assertNotEqual(wrapped_admin[0], wrapped_user[0])
                    self.assertTrue(
                        password_hasher.verify(wrapped_admin[0], legacy_digest)
                    )
                    self.assertTrue(
                        password_hasher.verify(wrapped_user[0], legacy_digest)
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT password,password_scheme FROM users WHERE id='u2'"
                        )[0],
                        (modern_hash, "argon2id"),
                    )

                    self.assertTrue(
                        verify_password(
                            wrapped_admin[0], wrapped_admin[1], legacy_password
                        )
                    )
                    self.assertFalse(
                        verify_password(
                            wrapped_admin[0], wrapped_admin[1], "wrong-fixture-password"
                        )
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT token_hash FROM admin_sessions WHERE username='old-admin'"
                        ),
                        [(hashlib.sha256(old_admin_session.encode()).hexdigest(),)],
                    )
                    self.assertIsNone(
                        account.authenticate_password("old-user", legacy_digest)
                    )
                    self.assertEqual(
                        account.authenticate_token(old_user_session)["id"], "u1"
                    )
                    with self.assertRaisesRegex(RuntimeError, "migrated passwords"):
                        command.downgrade(config, previous_revision)

                    self.assertEqual(
                        account.authenticate_password("old-user", legacy_password)[
                            "id"
                        ],
                        "u1",
                    )
                    stored, scheme = db.execute(
                        "SELECT password,password_scheme FROM users WHERE id='u1'"
                    )[0]
                    self.assertEqual(scheme, "argon2id")
                    self.assertTrue(password_hasher.verify(stored, legacy_password))
                    db.execute(
                        "UPDATE admins SET password=?,password_scheme='argon2id' WHERE username='old-admin'",
                        (password_hasher.hash(legacy_password),),
                    )

                    command.downgrade(config, previous_revision)
            finally:
                db.close()

    def test_clean_upgrade_builds_normalized_image_schema_and_hot_indexes(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "head")

            connection = sqlite3.connect(database_path)
            try:
                upgrade_state_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(metadata_upgrade_state)"
                    )
                }
                self.assertEqual(
                    upgrade_state_columns,
                    {
                        "provider",
                        "entity_type",
                        "provider_id",
                        "locale",
                        "upgrade_version",
                        "document_digest",
                        "completed_at",
                    },
                )
                columns = {
                    row[1]: row
                    for row in connection.execute("PRAGMA table_info(metadata_images)")
                }
                self.assertEqual(columns["locale"][3], 1)
                indexes = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
                self.assertTrue(
                    {
                        "idx_entity_provider_ids_provider_id",
                        "idx_library_jobs_global_queue",
                        "idx_catalog_search_grams_entity_locale",
                        "idx_catalog_root_search_grams_entity_locale",
                        "idx_catalog_search_row_lookup_entity_locale",
                        "idx_catalog_root_search_grams_lookup",
                        "idx_catalog_item_genres_covering",
                        "idx_catalog_artwork_selection_lookup",
                        "idx_catalog_collection_member_projection_page",
                        "idx_user_item_state_continue",
                        "idx_metadata_images_url_path_ready",
                        "idx_metadata_images_type_url_fetched",
                        "idx_metadata_images_local_path",
                        "idx_catalog_artwork_selection_local_path",
                        "idx_people_local_path",
                        "idx_screen_extractor_assets_local_path",
                        "idx_metadata_refresh_state_attempted",
                        "idx_metadata_missing_state_due",
                    }
                    <= indexes
                )
                for table, index in (
                    ("metadata_images", "idx_metadata_images_local_path"),
                    (
                        "catalog_artwork_selection",
                        "idx_catalog_artwork_selection_local_path",
                    ),
                    ("people", "idx_people_local_path"),
                    (
                        "screen_extractor_assets",
                        "idx_screen_extractor_assets_local_path",
                    ),
                ):
                    plan = connection.execute(
                        f"EXPLAIN QUERY PLAN SELECT 1 FROM {table} "
                        "WHERE local_path=? LIMIT 1",
                        ("cache-path",),
                    ).fetchall()
                    self.assertTrue(any(index in str(row) for row in plan), plan)
                playback_columns = {
                    row[1]: row
                    for row in connection.execute(
                        "PRAGMA table_info(playback_settings)"
                    )
                }
                preference_columns = {
                    row[1]: row
                    for row in connection.execute(
                        "PRAGMA table_info(account_preferences)"
                    )
                }
                self.assertEqual(
                    str(preference_columns["watch_history_enabled"][4]).strip("'\""),
                    "1",
                )
                intro_outro_columns = {
                    row[1]: row
                    for row in connection.execute(
                        "PRAGMA table_info(intro_outro_settings)"
                    )
                }
                self.assertIn(playback_columns["trickplay_workers"][4], {"1", "'1'"})
                self.assertIn(
                    playback_columns["trickplay_ffmpeg_threads"][4], {"4", "'4'"}
                )
                self.assertIn(
                    intro_outro_columns["intro_outro_workers"][4], {"1", "'1'"}
                )
                self.assertIn(
                    intro_outro_columns["intro_outro_ffmpeg_threads"][4],
                    {"4", "'4'"},
                )
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertIn("music_identity_keys", tables)
                self.assertIn("music_file_inventory", tables)
                self.assertNotIn("music_scan_diagnostics", tables)
                self.assertTrue(
                    {
                        "catalog_library_summary",
                        "catalog_root_search_grams",
                        "catalog_artwork_selection",
                        "catalog_collection_member_projection",
                        "intro_outro_comparison_state",
                        "user_follow_targets",
                        "catalog_admissions",
                        "notifications",
                        "bazarr_series_mappings",
                        "bazarr_episode_mappings",
                        "bazarr_movie_mappings",
                        "metadata_refresh_state",
                        "metadata_missing_state",
                        "catalog_music_album_page",
                        "catalog_music_album_page_status",
                        "catalog_search_row_lookup",
                        "user_playlists",
                        "user_playlist_items",
                    }
                    <= tables
                )
                self.assertTrue(
                    {
                        "ix_user_playlists_user_updated",
                        "ix_user_playlist_items_order",
                    }
                    <= indexes
                )
                playlist_triggers = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='trigger'"
                    )
                }
                self.assertTrue(
                    {
                        "user_playlist_items_track_only_insert",
                        "user_playlist_items_track_only_update",
                    }
                    <= playlist_triggers
                )
                self.assertTrue(
                    {
                        "idx_music_album_page_title",
                        "idx_music_album_page_release",
                        "idx_music_album_page_added",
                        "idx_music_album_page_last_added",
                    }
                    <= indexes
                )
                refresh_state_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(metadata_refresh_state)"
                    )
                }
                self.assertTrue(
                    {
                        "entity_id",
                        "last_attempted_at",
                        "last_completed_at",
                        "last_error",
                    }
                    <= refresh_state_columns
                )
                missing_state_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(metadata_missing_state)"
                    )
                }
                self.assertTrue(
                    {
                        "provider",
                        "entity_type",
                        "provider_id",
                        "locale",
                        "state",
                        "attempts",
                        "next_attempt_at",
                        "source_job_id",
                        "error",
                        "created_at",
                        "updated_at",
                    }
                    <= missing_state_columns
                )
                series_mapping_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(bazarr_series_mappings)"
                    )
                }
                episode_mapping_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(bazarr_episode_mappings)"
                    )
                }
                movie_mapping_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(bazarr_movie_mappings)"
                    )
                }
                self.assertTrue(
                    {"series_entity_id", "bazarr_series_id", "state"}
                    <= series_mapping_columns
                )
                self.assertTrue(
                    {
                        "media_file_id",
                        "target_path",
                        "size",
                        "modified_ns",
                        "quick_fingerprint",
                        "bazarr_episode_id",
                        "subtitles_json",
                    }
                    <= episode_mapping_columns
                )
                self.assertTrue(
                    {
                        "media_file_id",
                        "entity_id",
                        "library_id",
                        "target_path",
                        "size",
                        "modified_ns",
                        "quick_fingerprint",
                        "bazarr_movie_id",
                        "state",
                        "title",
                        "subtitles_json",
                    }
                    <= movie_mapping_columns
                )
                self.assertNotIn("notification_push_subscriptions", tables)
                self.assertNotIn("notification_push_outbox", tables)
                follow_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(user_follow_targets)"
                    )
                }
                self.assertTrue(
                    {
                        "user_id",
                        "library_id",
                        "target_type",
                        "provider",
                        "provider_id",
                        "entity_id",
                    }
                    <= follow_columns
                )
                notification_columns = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(notifications)")
                }
                self.assertTrue(
                    {
                        "user_id",
                        "kind",
                        "entity_id",
                        "series_id",
                        "dedupe_key",
                        "read_at",
                    }
                    <= notification_columns
                )
                genre_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(catalog_item_genres)"
                    )
                }
                self.assertTrue({"library_id", "entity_type"} <= genre_columns)
                artwork_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(catalog_artwork_selection)"
                    )
                }
                self.assertIn("provider", artwork_columns)
                account_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(users)")
                }
                session_columns = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(user_sessions)")
                }
                self.assertTrue({"password_scheme", "role"} <= account_columns)
                self.assertTrue(
                    {"user_id", "token_hash", "expires_at"} <= session_columns
                )
                self.assertNotIn("admins", tables)
                self.assertNotIn("admin_sessions", tables)
                invite_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(invites)")
                }
                self.assertTrue(
                    {"id", "url", "max_uses", "used_uses", "expires_at", "created_at"}
                    <= invite_columns
                )
                self.assertIn(
                    "invite_library_access",
                    tables,
                )
            finally:
                connection.close()

    def test_playback_access_leases_are_revoked_with_auth_or_worker_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            command.upgrade(self._config(database_path), "head")

            connection = sqlite3.connect(database_path)
            try:
                connection.execute("PRAGMA foreign_keys=OFF")
                connection.execute(
                    "INSERT INTO user_sessions "
                    "(id,user_id,token_hash,expires_at,created_at,last_seen_at) "
                    "VALUES('auth-session','user-1','hash-1','2999-01-01','now','now')"
                )
                connection.execute(
                    "INSERT INTO user_sessions "
                    "(id,user_id,token_hash,expires_at,created_at,last_seen_at) "
                    "VALUES('auth-session-2','user-1','hash-2','2999-01-01','now','now')"
                )
                connection.execute(
                    "INSERT INTO playback_sessions "
                    "(id,user_id,entity_id,source_id,mode,state,created_at,expires_at) "
                    "VALUES('worker-session','user-1','entity-1','source-1','remux','ready','now','2999-01-01')"
                )
                connection.executemany(
                    "INSERT INTO playback_access_leases "
                    "(id,token_hash,user_id,auth_session_id,entity_id,source_id,"
                    "playback_session_id,created_at,expires_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            "lease-auth",
                            "hash-auth",
                            "user-1",
                            "auth-session",
                            "entity-1",
                            "source-1",
                            None,
                            "now",
                            "2999-01-01",
                        ),
                        (
                            "lease-worker",
                            "hash-worker",
                            "user-1",
                            "auth-session-2",
                            "entity-1",
                            "source-1",
                            "worker-session",
                            "now",
                            "2999-01-01",
                        ),
                    ],
                )
                connection.execute(
                    "UPDATE user_sessions SET revoked_at='revoked' WHERE id='auth-session'"
                )
                revoked = {
                    row[0]: row[1]
                    for row in connection.execute(
                        "SELECT id,revoked_at FROM playback_access_leases"
                    )
                }
                self.assertEqual(revoked["lease-auth"], "revoked")
                self.assertIsNone(revoked["lease-worker"])

                connection.execute(
                    "UPDATE playback_sessions SET state='stopping' "
                    "WHERE id='worker-session'"
                )
                self.assertIsNotNone(
                    connection.execute(
                        "SELECT revoked_at FROM playback_access_leases WHERE id='lease-worker'"
                    ).fetchone()[0]
                )
            finally:
                connection.close()

    def test_search_write_index_migration_preserves_legacy_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0053_music_album_page")

            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    "INSERT INTO catalog_search(entity_id,library_id,locale,title) "
                    "VALUES(?,?,?,?)",
                    ("entity-1", "library-1", "en", "Example album"),
                )
                connection.execute(
                    "INSERT INTO catalog_search(entity_id,library_id,locale,title) "
                    "VALUES(?,?,?,?)",
                    ("entity-1", "library-1", "en", "Example duplicate"),
                )
                legacy_rowids = {
                    row[0]
                    for row in connection.execute(
                        "SELECT rowid FROM catalog_search WHERE entity_id=?",
                        ("entity-1",),
                    )
                }
                connection.commit()
            finally:
                connection.close()

            command.upgrade(config, "head")
            connection = sqlite3.connect(database_path)
            try:
                mapped_rowids = {
                    row[0]
                    for row in connection.execute(
                        "SELECT search_rowid FROM catalog_search_row_lookup "
                        "WHERE entity_id=? AND locale=?",
                        ("entity-1", "en"),
                    )
                }
                self.assertEqual(mapped_rowids, legacy_rowids)
                plan = connection.execute(
                    "EXPLAIN QUERY PLAN SELECT search_rowid "
                    "FROM catalog_search_row_lookup WHERE entity_id=? AND locale=?",
                    ("entity-1", "en"),
                ).fetchall()
                self.assertTrue(
                    any(
                        "PRIMARY KEY" in str(row).upper()
                        or "SEARCH" in str(row).upper()
                        for row in plan
                    ),
                    plan,
                )
                root_plan = connection.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM catalog_root_search_grams "
                    "WHERE entity_id=? AND locale=?",
                    ("entity-1", "en"),
                ).fetchall()
                self.assertTrue(
                    any(
                        "idx_catalog_root_search_grams_entity_locale" in str(row)
                        for row in root_plan
                    ),
                    root_plan,
                )
            finally:
                connection.close()

    def test_bazarr_movie_mapping_migration_has_a_reversible_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0079_provider_enablement")
            command.downgrade(config, "0043_bazarr_mapping_cache")

            connection = sqlite3.connect(database_path)
            try:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertNotIn("bazarr_movie_mappings", tables)
            finally:
                connection.close()

            command.upgrade(config, "head")
            connection = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                        ("bazarr_movie_mappings",),
                    ).fetchone()[0],
                    1,
                )
            finally:
                connection.close()

    def test_artist_follow_migration_backfills_tracks_and_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0048_music_artist_credits")
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    "INSERT INTO users(id,username,password) VALUES(?,?,?)",
                    ("user-1", "viewer", "hash"),
                )
                connection.execute(
                    "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        "music-1",
                        "Music",
                        "music",
                        "/music",
                        "2026-01-01",
                        "2026-01-01",
                    ),
                )
                connection.execute(
                    "INSERT INTO library_entities(id,library_id,entity_type,relative_path,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        "track-1",
                        "music-1",
                        "track",
                        "Album/01.mp3",
                        "2026-01-01",
                        "2026-01-01",
                    ),
                )
                connection.execute(
                    "INSERT INTO media_files(id,entity_id,relative_path,role) VALUES(?,?,?,?)",
                    ("media-1", "track-1", "Album/01.mp3", "media"),
                )
                connection.commit()
            finally:
                connection.close()

            command.upgrade(config, "0079_provider_enablement")
            connection = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    connection.execute(
                        "SELECT entity_id,entity_type FROM catalog_admissions"
                    ).fetchall(),
                    [("track-1", "track")],
                )
                notification_columns = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(notifications)")
                }
                self.assertIn("artist_id", notification_columns)
                follow_sql = connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='user_follow_targets'"
                ).fetchone()[0]
                self.assertIn("'artist'", follow_sql)
                self.assertIn("'musicbrainz'", follow_sql)
                admission_sql = connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='catalog_admissions'"
                ).fetchone()[0]
                self.assertIn("'track'", admission_sql)
                notification_sql = connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='notifications'"
                ).fetchone()[0]
                self.assertIn("'new_release'", notification_sql)
            finally:
                connection.close()

            command.downgrade(config, "0048_music_artist_credits")
            connection = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM catalog_admissions WHERE entity_type='track'"
                    ).fetchone()[0],
                    0,
                )
                self.assertNotIn(
                    "artist_id",
                    {
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(notifications)"
                        )
                    },
                )
            finally:
                connection.close()

    def test_avatar_migration_preserves_existing_accounts_without_avatar_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0035_subtitle_outline_default")
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    "INSERT INTO users(id,username,password) VALUES(?,?,?)",
                    ("user-1", "Alex", "password"),
                )
                connection.commit()
            finally:
                connection.close()

            command.upgrade(config, "head")
            connection = sqlite3.connect(database_path)
            try:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertIn("user_avatars", tables)
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM user_avatars WHERE user_id=?",
                        ("user-1",),
                    ).fetchone()[0],
                    0,
                )
                columns = {
                    row[1]: row
                    for row in connection.execute("PRAGMA table_info(user_avatars)")
                }
                self.assertEqual(
                    set(columns),
                    {"user_id", "version", "file_format", "created_at", "updated_at"},
                )
            finally:
                connection.close()

    def test_legacy_invites_are_migrated_to_single_use_records(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0013_invite_hardening")
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    "INSERT INTO invites(url,expires_at,consumed_at) VALUES(?,?,?)",
                    ("legacy-hash", "2030-01-01T00:00:00+00:00", None),
                )
                connection.commit()
            finally:
                connection.close()
            command.upgrade(config, "head")
            connection = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    connection.execute(
                        "SELECT max_uses,used_uses,expires_at FROM invites WHERE url='legacy-hash'"
                    ).fetchone(),
                    (1, 0, "2030-01-01T00:00:00+00:00"),
                )
                self.assertTrue(
                    connection.execute(
                        "SELECT id FROM invites WHERE url='legacy-hash'"
                    ).fetchone()[0]
                )
            finally:
                connection.close()

    def test_existing_sessions_receive_legacy_devices(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0032_playback_language_preferences")
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    "INSERT INTO users(id,username,password) VALUES(?,?,?)",
                    ("user-1", "legacy", "hash"),
                )
                connection.execute(
                    "INSERT INTO user_sessions(id,user_id,token_hash,expires_at,created_at,last_seen_at) VALUES(?,?,?,?,?,?)",
                    (
                        "session-1",
                        "user-1",
                        "token-hash",
                        "2099-01-01T00:00:00+00:00",
                        "2026-01-01T00:00:00+00:00",
                        "2026-01-02T00:00:00+00:00",
                    ),
                )
                connection.commit()
            finally:
                connection.close()

            command.upgrade(config, "head")
            connection = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    connection.execute("""
                        SELECT s.device_id,d.device_key,d.device_type
                          FROM user_sessions s JOIN user_devices d ON d.id=s.device_id
                         WHERE s.id='session-1'
                        """).fetchone()[1:],
                    ("legacy", "unknown"),
                )
            finally:
                connection.close()

    def test_subtitle_style_columns_are_removed_but_account_preferences_remain(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0034_intro_outro_comparison_state")
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    "INSERT INTO users(id,username,password) VALUES(?,?,?)",
                    ("user-1", "viewer", "hash"),
                )
                connection.execute(
                    "INSERT INTO account_preferences(user_id,subtitle_border_size,subtitle_language) VALUES(?,?,?)",
                    ("user-1", 0, "ja"),
                )
                connection.commit()
            finally:
                connection.close()

            command.upgrade(config, "0035_subtitle_outline_default")
            connection = sqlite3.connect(database_path)
            try:
                before_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(account_preferences)"
                    )
                }
                column = next(
                    row
                    for row in connection.execute(
                        "PRAGMA table_info(account_preferences)"
                    )
                    if row[1] == "subtitle_border_size"
                )
                self.assertEqual(str(column[4]).strip("'\""), "2")
                self.assertEqual(
                    connection.execute(
                        "SELECT subtitle_border_size FROM account_preferences WHERE user_id=?",
                        ("user-1",),
                    ).fetchone()[0],
                    0.0,
                )
            finally:
                connection.close()

            command.upgrade(config, "0079_provider_enablement")
            connection = sqlite3.connect(database_path)
            try:
                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(account_preferences)"
                    )
                }
                self.assertEqual(
                    before_columns - columns,
                    {
                        "subtitle_font_family",
                        "subtitle_bold",
                        "subtitle_text_scale",
                        "subtitle_font_color",
                        "subtitle_border_size",
                        "subtitle_border_color",
                        "subtitle_background_color",
                        "subtitle_background_opacity",
                        "subtitle_renderer",
                    },
                )
                self.assertIn("subtitle_language", columns)
                self.assertIn("locale", columns)
                self.assertIn("watch_history_enabled", columns)
                self.assertEqual(
                    connection.execute(
                        "SELECT subtitle_language FROM account_preferences WHERE user_id=?",
                        ("user-1",),
                    ).fetchone()[0],
                    "ja",
                )
                connection.execute(
                    "INSERT INTO users(id,username,password) VALUES(?,?,?)",
                    ("user-2", "new-viewer", "hash"),
                )
                connection.execute(
                    "INSERT INTO account_preferences(user_id) VALUES(?)",
                    ("user-2",),
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT watch_history_enabled FROM account_preferences WHERE user_id=?",
                        ("user-2",),
                    ).fetchone()[0],
                    1,
                )
            finally:
                connection.close()

            command.downgrade(config, "0044_bazarr_movie_mapping_cache")
            connection = sqlite3.connect(database_path)
            try:
                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(account_preferences)"
                    )
                }
                self.assertTrue(
                    {
                        "subtitle_font_family",
                        "subtitle_bold",
                        "subtitle_text_scale",
                        "subtitle_font_color",
                        "subtitle_border_size",
                        "subtitle_border_color",
                        "subtitle_background_color",
                        "subtitle_background_opacity",
                        "subtitle_renderer",
                    }
                    <= columns
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT subtitle_border_size,subtitle_renderer FROM account_preferences WHERE user_id=?",
                        ("user-1",),
                    ).fetchone(),
                    (2.0, "native"),
                )
            finally:
                connection.close()

    def test_catalog_performance_migration_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0079_provider_enablement")
            command.downgrade(config, "0006_analysis_worker_limits")
            connection = sqlite3.connect(database_path)
            try:
                genre_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(catalog_item_genres)"
                    )
                }
                self.assertNotIn("library_id", genre_columns)
                self.assertNotIn("entity_type", genre_columns)
            finally:
                connection.close()
            command.upgrade(config, "head")

    def test_artwork_selection_rebuild_migration_marks_ready_models_dirty(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0009_artwork_selection_provider")
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    "UPDATE catalog_read_model_status SET state='ready' WHERE id=1"
                )
                connection.commit()
            finally:
                connection.close()
            command.upgrade(config, "head")
            connection = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    connection.execute(
                        "SELECT state FROM catalog_read_model_status WHERE id=1"
                    ).fetchone()[0],
                    "building",
                )
            finally:
                connection.close()

    def test_upgrade_deduplicates_neutral_images_before_enforcing_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "orchestrator.db"
            config = self._config(database_path)
            command.upgrade(config, "0004_catalog_read_model_progress")
            connection = sqlite3.connect(database_path)
            try:
                connection.executescript("""
                    DROP TABLE metadata_images;
                    CREATE TABLE metadata_images (
                        provider TEXT NOT NULL,entity_type TEXT NOT NULL,
                        provider_id TEXT NOT NULL,locale TEXT,image_type TEXT NOT NULL,
                        image_url TEXT NOT NULL,local_path TEXT,fetched_at TEXT,
                        expires_at TEXT,blur_hash TEXT,
                        PRIMARY KEY(provider,entity_type,provider_id,locale,image_type,image_url)
                    );
                    INSERT INTO metadata_images VALUES(
                        'tmdb','movie','10',NULL,'Primary','poster','old','2026-01-01',NULL,NULL
                    );
                    INSERT INTO metadata_images VALUES(
                        'tmdb','movie','10',NULL,'Primary','poster','new','2026-01-02',NULL,NULL
                    );
                    """)
                connection.commit()
            finally:
                connection.close()

            command.upgrade(config, "head")
            connection = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    connection.execute(
                        "SELECT locale,local_path,COUNT(*) FROM metadata_images"
                    ).fetchall(),
                    [("", "new", 1)],
                )
            finally:
                connection.close()
