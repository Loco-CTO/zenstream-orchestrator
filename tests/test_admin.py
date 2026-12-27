import hashlib
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic import command
from app.config import Config
from app.database import DatabaseHandler
from app.models.account import Account
from app.models.admin import Admin


class AdminAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.baseline = (
            Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "base.db"
        )
        command.upgrade(Config._alembic(cls.baseline), "head")

    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database = directory / "admin.db"
        shutil.copyfile(self.baseline, database)
        self.db = DatabaseHandler("sqlite", {}, str(database))
        self.addCleanup(self.db.close)
        self.account = Account(self.db)
        self.admin = Admin("root", self.account)

    def insert_account(
        self, *, password=None, scheme="argon2id", disabled=False, role="root"
    ):
        self.db.execute(
            "INSERT INTO users(id,username,password,password_scheme,role,disabled) "
            "VALUES('fixture-admin','root',?,?,?,?)",
            (password or Admin.hash_password("secret"), scheme, role, int(disabled)),
        )

    def test_login_and_session_authentication_are_local(self):
        self.insert_account()
        token = self.admin.login("secret")
        self.assertTrue(token)
        self.assertTrue(self.admin.authenticate(token))
        self.assertFalse(self.admin.authenticate("unrelated-token"))
        [(stored,)] = self.db.read_execute("SELECT token_hash FROM user_sessions")
        self.assertNotEqual(stored, token)
        self.assertEqual(stored, hashlib.sha256(token.encode()).hexdigest())

    def test_disabled_admin_cannot_login(self):
        self.insert_account(disabled=True, role="admin")
        self.assertFalse(self.admin.login("secret"))

    def test_expired_session_is_rejected(self):
        self.insert_account()
        token = self.admin.login("secret")
        expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.db.execute("UPDATE user_sessions SET expires_at=?", (expired,))
        self.assertFalse(self.admin.authenticate(token))

    def test_wrapped_legacy_password_is_upgraded_after_login(self):
        legacy_digest = hashlib.sha256(b"secret").hexdigest()
        wrapped_hash = Admin.hash_password(legacy_digest)
        self.insert_account(password=wrapped_hash, scheme="argon2id-sha256")
        self.assertTrue(self.admin.login("secret"))
        [(password, scheme)] = self.db.read_execute(
            "SELECT password,password_scheme FROM users WHERE username='root'"
        )
        self.assertEqual(scheme, "argon2id")
        self.assertNotEqual(password, wrapped_hash)

    def test_disabling_admin_revokes_sessions(self):
        self.insert_account(role="admin")
        token = self.admin.login("secret")
        self.assertTrue(self.account.set_disabled("fixture-admin", True)["disabled"])
        self.assertFalse(self.admin.authenticate(token))
        self.assertFalse(
            self.db.read_execute(
                "SELECT 1 FROM user_sessions WHERE user_id='fixture-admin' AND revoked_at IS NULL"
            )
        )


if __name__ == "__main__":
    unittest.main()
