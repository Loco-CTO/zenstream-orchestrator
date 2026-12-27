"""Tests for an unexposed component of a future account migration."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config
from app.account_transfer_offline import (
    OfflineTransferConflict,
    transfer_offline_selections,
)

ROOT = Path(__file__).resolve().parents[2]


class OfflineSelectionTransferTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.database = Path(cls.directory.name, "schema.db")
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", (ROOT / "migrations").as_posix())
        config.set_main_option("sqlalchemy.url", f"sqlite:///{cls.database.as_posix()}")
        config.attributes["fresh_installation"] = True
        command.upgrade(config, "0080_unified_accounts")

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        with closing(sqlite3.connect(self.database)) as source:
            source.backup(self.db)
        self.db.execute("PRAGMA foreign_keys=ON")
        for user in ("source", "destination", "other"):
            self.db.execute(
                "INSERT INTO users(id,username,password,password_scheme) VALUES(?,?,?,?)",
                (user, user, "fixture", "argon2id"),
            )
        self.db.execute(
            "INSERT INTO offline_selections(id,user_id,root_id,root_type,language,state,created_at) "
            "VALUES('selection','source','movie','movie','en','ready','2026')"
        )
        self.db.execute(
            "INSERT INTO offline_selection_items(selection_id,entity_id,payload,ordinal) "
            "VALUES('selection','episode','{}',0)"
        )
        self.db.execute(
            "INSERT INTO offline_assets(id,entity_id,request_json,state,result_json,created_ms,updated_ms) "
            "VALUES('asset','episode','{}','ready','{}',1,1)"
        )
        self.db.execute(
            "INSERT INTO offline_asset_reservations(asset_id,selection_id,user_id,expires_ms) "
            "VALUES('asset','selection','source',1000)"
        )
        self.db.commit()
        self.snapshot = self.db.execute(
            "SELECT id,root_id,root_type,language,state,created_at,error_code "
            "FROM offline_selections WHERE user_id='source' ORDER BY id"
        ).fetchall()

    def test_moves_selection_and_reservation_without_changing_ids_or_children(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            result = transfer_offline_selections(
                self.db.cursor(), "source", "destination", self.snapshot
            )
        self.assertEqual(result, {"selections": 1, "reservations": 1})
        self.assertEqual(
            self.db.execute("SELECT id,user_id FROM offline_selections").fetchone(),
            ("selection", "destination"),
        )
        self.assertEqual(
            self.db.execute(
                "SELECT asset_id,selection_id,user_id FROM offline_asset_reservations"
            ).fetchone(),
            ("asset", "selection", "destination"),
        )
        self.assertEqual(
            self.db.execute(
                "SELECT selection_id,entity_id FROM offline_selection_items"
            ).fetchone(),
            ("selection", "episode"),
        )

    def test_stale_snapshot_does_not_move_data(self):
        self.db.execute(
            "UPDATE offline_selections SET state='changed' WHERE id='selection'"
        )
        self.db.commit()
        with self.assertRaises(OfflineTransferConflict), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            transfer_offline_selections(
                self.db.cursor(), "source", "destination", self.snapshot
            )
        self.assertEqual(
            self.db.execute("SELECT user_id FROM offline_selections").fetchone(),
            ("source",),
        )

    def test_repeated_transfer_with_old_snapshot_is_rejected(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            transfer_offline_selections(
                self.db.cursor(), "source", "destination", self.snapshot
            )
        with self.assertRaises(OfflineTransferConflict), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            transfer_offline_selections(
                self.db.cursor(), "source", "destination", self.snapshot
            )
        self.assertEqual(
            self.db.execute("SELECT user_id FROM offline_selections").fetchone(),
            ("destination",),
        )

    def test_inconsistent_reservation_is_rejected(self):
        self.db.execute("UPDATE offline_asset_reservations SET user_id='other'")
        self.db.commit()
        with self.assertRaises(OfflineTransferConflict), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            transfer_offline_selections(
                self.db.cursor(), "source", "destination", self.snapshot
            )
        self.assertEqual(
            self.db.execute("SELECT user_id FROM offline_selections").fetchone(),
            ("source",),
        )

    def test_failure_after_selection_update_rolls_back_both_owners(self):
        self.db.execute(
            "CREATE TRIGGER fail_reservation BEFORE UPDATE ON offline_asset_reservations "
            "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END"
        )
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            transfer_offline_selections(
                self.db.cursor(), "source", "destination", self.snapshot
            )
        self.assertEqual(
            self.db.execute("SELECT user_id FROM offline_selections").fetchone(),
            ("source",),
        )
        self.assertEqual(
            self.db.execute(
                "SELECT user_id FROM offline_asset_reservations"
            ).fetchone(),
            ("source",),
        )


if __name__ == "__main__":
    unittest.main()
