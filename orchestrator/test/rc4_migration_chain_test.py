import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[2]


class Rc4MigrationChainTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "database.db"
        self.config = Config(str(ROOT / "alembic.ini"))
        self.config.set_main_option("script_location", (ROOT / "migrations").as_posix())
        self.config.set_main_option(
            "sqlalchemy.url", f"sqlite:///{self.path.as_posix()}"
        )
        command.upgrade(self.config, "0080_unified_accounts")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO users(id, username, password) VALUES ('fixture', 'fixture', 'unused')"
            )

    def test_0080_upgrade_and_downgrade_preserves_existing_account(self):
        self.assertEqual(
            ScriptDirectory.from_config(self.config).get_heads(),
            ["0088_remove_legacy_admin_mapping"],
        )
        command.upgrade(self.config, "head")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO user_subtitle_permissions(user_id) VALUES ('fixture')"
            )
            self.assertEqual(
                db.execute(
                    "SELECT allow_upload, allow_replacement FROM user_subtitle_permissions"
                ).fetchone(),
                (0, 0),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE user_subtitle_permissions SET allow_replacement=1")
        command.downgrade(self.config, "0080_unified_accounts")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT username FROM users WHERE id='fixture'").fetchone(),
                ("fixture",),
            )
        command.upgrade(self.config, "head")

    def test_0085_downgrade_refuses_to_discard_invitation_history(self):
        command.upgrade(self.config, "0085_account_sync_receipts")
        with closing(sqlite3.connect(self.path)) as db, db:
            columns = {
                row[1] for row in db.execute("PRAGMA table_info(invites)").fetchall()
            }
            self.assertIn("revoked_at", columns)
            db.execute(
                "INSERT INTO invites(id,url,max_uses,used_uses,created_at,revoked_at) "
                "VALUES ('invite','sha256',1,0,'2026','2026')"
            )

        with self.assertRaisesRegex(RuntimeError, "invitation revocation history"):
            command.downgrade(self.config, "0084_legacy_0083_repair")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchall(),
                [("0085_account_sync_receipts",)],
            )

    def test_scope_migration_keeps_preexisting_preparations_without_a_snapshot(self):
        command.upgrade(self.config, "0085_account_sync_receipts")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO account_consolidation_preparations "
                "(id,request_id,server_id,source_id,destination_id,created_at,expires_at) "
                "VALUES('existing','request','server','source','destination','2026','2027')"
            )
        command.upgrade(self.config, "head")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT request_id,server_scope_digest FROM account_consolidation_preparations"
                ).fetchall(),
                [("request", None)],
            )
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        command.downgrade(self.config, "0085_account_sync_receipts")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT request_id FROM account_consolidation_preparations"
                ).fetchall(),
                [("request",)],
            )

    def test_consolidation_downgrade_preserves_committed_recovery_receipt(self):
        command.upgrade(self.config, "head")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO account_consolidation_receipts VALUES "
                "('operation','review','source','fixture','server','2026','{}')"
            )
        with self.assertRaisesRegex(RuntimeError, "pre-transfer backup"):
            command.downgrade(self.config, "0085_account_sync_receipts")
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(
                db.execute(
                    "SELECT preparation_id FROM account_consolidation_receipts"
                ).fetchall(),
                [("operation",)],
            )
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchone(),
                ("0087_consolidation_reviews",),
            )

    def test_legacy_subtitle_revision_preserves_permissions(self):
        command.upgrade(self.config, "0081_subtitle_permissions")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO user_subtitle_permissions VALUES ('fixture', 1, 1)")
        command.upgrade(self.config, "head")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT allow_upload, allow_replacement FROM user_subtitle_permissions WHERE user_id='fixture'"
                ).fetchone(),
                (1, 1),
            )
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchall(),
                [("0088_remove_legacy_admin_mapping",)],
            )
        command.downgrade(self.config, "0081_subtitle_permissions")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT allow_upload, allow_replacement FROM user_subtitle_permissions WHERE user_id='fixture'"
                ).fetchone(),
                (1, 1),
            )
        command.upgrade(self.config, "head")

    def test_legacy_incompatible_table_stops_upgrade(self):
        command.upgrade(self.config, "0081_subtitle_permissions")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE user_subtitle_permissions")
            db.execute(
                "CREATE TABLE user_subtitle_permissions (user_id TEXT PRIMARY KEY)"
            )
        with self.assertRaisesRegex(RuntimeError, "incompatible"):
            command.upgrade(self.config, "head")

    def test_prepared_account_revision_keeps_preparation(self):
        command.upgrade(self.config, "0081_consolidation_prepare")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO account_consolidation_preparations (id, request_id, server_id, source_id, destination_id, created_at, expires_at) VALUES ('p', 'r', 's', 'source', 'destination', '2026', '2027')"
            )
        command.upgrade(self.config, "head")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT request_id FROM account_consolidation_preparations WHERE id='p'"
                ).fetchone(),
                ("r",),
            )

    def test_legacy_0083_repairs_missing_account_tables_without_losing_data(self):
        command.upgrade(self.config, "0083_subtitle_pending")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO user_subtitle_permissions VALUES ('fixture', 1, 1)")
            db.execute(
                "INSERT INTO subtitle_pending_writes VALUES ('directory', 'op', 'upload', 'submitted', 1, '{}')"
            )
            for table in (
                "account_consolidation_sync_snapshots",
                "account_consolidation_epoch_snapshots",
                "account_consolidation_observations",
                "account_consolidation_preparations",
            ):
                db.execute(f"DROP TABLE {table}")
        command.upgrade(self.config, "head")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT allow_upload, allow_replacement FROM user_subtitle_permissions"
                ).fetchone(),
                (1, 1),
            )
            self.assertEqual(
                db.execute(
                    "SELECT operation_id, state FROM subtitle_pending_writes"
                ).fetchone(),
                ("op", "submitted"),
            )
            self.assertIsNotNone(
                db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='account_consolidation_preparations'"
                ).fetchone()
            )
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchall(),
                [("0088_remove_legacy_admin_mapping",)],
            )

    def test_legacy_0083_partial_account_schema_fails_closed(self):
        command.upgrade(self.config, "0083_subtitle_pending")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE account_consolidation_sync_snapshots")
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            command.upgrade(self.config, "head")

    def test_legacy_0083_missing_history_does_not_create_account_tables(self):
        command.upgrade(self.config, "0083_subtitle_pending")
        with closing(sqlite3.connect(self.path)) as db, db:
            for table in (
                "account_consolidation_sync_snapshots",
                "account_consolidation_epoch_snapshots",
                "account_consolidation_observations",
                "account_consolidation_preparations",
                "subtitle_write_history",
            ):
                db.execute(f"DROP TABLE {table}")
        with self.assertRaisesRegex(RuntimeError, "subtitle_write_history"):
            command.upgrade(self.config, "head")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='account_consolidation_preparations'"
                ).fetchone()
            )
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchall(),
                [("0083_subtitle_pending",)],
            )

    def test_both_provisional_heads_merge_without_losing_state(self):
        command.upgrade(self.config, "0081_consolidation_prepare")
        command.upgrade(self.config, "0081_subtitle_permissions")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO user_subtitle_permissions VALUES ('fixture', 1, 1)")
            db.execute(
                "INSERT INTO account_consolidation_preparations (id, request_id, server_id, source_id, destination_id, created_at, expires_at) VALUES ('p', 'r', 's', 'source', 'destination', '2026', '2027')"
            )
            self.assertEqual(
                len(db.execute("SELECT version_num FROM alembic_version").fetchall()), 2
            )
        command.upgrade(self.config, "head")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT allow_upload, allow_replacement FROM user_subtitle_permissions"
                ).fetchone(),
                (1, 1),
            )
            self.assertEqual(
                db.execute(
                    "SELECT request_id FROM account_consolidation_preparations"
                ).fetchone(),
                ("r",),
            )
        command.downgrade(self.config, "0081_consolidation_prepare")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                {
                    row[0]
                    for row in db.execute("SELECT version_num FROM alembic_version")
                },
                {"0081_consolidation_prepare", "0081_subtitle_permissions"},
            )
            self.assertEqual(
                db.execute(
                    "SELECT request_id FROM account_consolidation_preparations"
                ).fetchone(),
                ("r",),
            )
            self.assertEqual(
                db.execute(
                    "SELECT allow_upload, allow_replacement FROM user_subtitle_permissions"
                ).fetchone(),
                (1, 1),
            )


if __name__ == "__main__":
    unittest.main()
