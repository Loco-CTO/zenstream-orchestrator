import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config
from app.database import DatabaseHandler
from app.models.account import Account

ROOT = Path(__file__).resolve().parents[2]


class RetiredAdminMappingTest(unittest.TestCase):
    def test_upgrade_removes_aliases_and_preserves_accounts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "test.db")
            config = Config(str(ROOT / "alembic.ini"))
            config.set_main_option("script_location", str(ROOT / "migrations"))
            config.set_main_option("sqlalchemy.url", f"sqlite:///{path.as_posix()}")
            command.upgrade(config, "0087_consolidation_reviews")
            db = DatabaseHandler("sqlite", {}, str(path))
            try:
                account = Account(db)
                root = account.create("root-admin", "test-password-123")
                pending = account.create("pending-admin", "test-password-456")
                db.execute("UPDATE users SET role='root' WHERE id=?", (root["id"],))
                db.execute("UPDATE users SET role='admin' WHERE id=?", (pending["id"],))
                db.execute(
                    "INSERT INTO legacy_admin_identities VALUES(?,?,?)",
                    ("root", root["id"], 0),
                )
                db.execute(
                    "INSERT INTO legacy_admin_identities VALUES(?,?,?)",
                    ("pending", pending["id"], 1),
                )
            finally:
                db.close()

            command.upgrade(config, "head")
            with closing(sqlite3.connect(path)) as connection:
                self.assertIsNone(
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='legacy_admin_identities'"
                    ).fetchone()
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT username,role,disabled FROM users ORDER BY username"
                    ).fetchall(),
                    [("pending-admin", "admin", 1), ("root-admin", "root", 0)],
                )
            db = DatabaseHandler("sqlite", {}, str(path))
            try:
                account = Account(db)
                self.assertIsNotNone(
                    account.login_session(
                        "root-admin", "test-password-123", require_administrator=True
                    )
                )
                self.assertIsNone(
                    account.login_session(
                        "root", "test-password-123", require_administrator=True
                    )
                )
            finally:
                db.close()
            command.downgrade(config, "0087_consolidation_reviews")
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT * FROM legacy_admin_identities"
                    ).fetchall(),
                    [],
                )
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM users").fetchone(), (2,)
                )
