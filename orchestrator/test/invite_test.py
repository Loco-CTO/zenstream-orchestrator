import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.database import DatabaseHandler
from app.models.invite import Invite


class InviteTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "invites.sqlite")
        self.db = DatabaseHandler("sqlite", {}, self.path)
        self.db.write_many(
            [
                (
                    "CREATE TABLE users(id TEXT PRIMARY KEY,username TEXT UNIQUE NOT NULL,password TEXT NOT NULL,password_scheme TEXT NOT NULL,disabled INTEGER NOT NULL DEFAULT 0)",
                    (),
                ),
                (
                    "CREATE TABLE user_sessions(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,token_hash TEXT UNIQUE NOT NULL,expires_at TEXT NOT NULL,created_at TEXT NOT NULL,last_seen_at TEXT NOT NULL)",
                    (),
                ),
                ("CREATE TABLE libraries(id TEXT PRIMARY KEY,name TEXT NOT NULL)", ()),
                (
                    "CREATE TABLE invites(id TEXT PRIMARY KEY,url TEXT UNIQUE NOT NULL,max_uses INTEGER,used_uses INTEGER NOT NULL,expires_at TEXT,created_at TEXT NOT NULL,revoked_at TEXT)",
                    (),
                ),
                (
                    "CREATE TABLE invite_library_access(invite_id TEXT NOT NULL,library_id TEXT NOT NULL,PRIMARY KEY(invite_id,library_id))",
                    (),
                ),
                (
                    "CREATE TABLE user_library_access(user_id TEXT NOT NULL,library_id TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(user_id,library_id))",
                    (),
                ),
            ]
        )
        self.db.write_many(
            [("INSERT INTO libraries(id,name) VALUES(?,?)", ("movies", "Movies"))]
        )
        self.invites = Invite.__new__(Invite)
        self.invites._db = self.db

    def tearDown(self):
        self.db.close()

    def test_registration_uses_session_expiry_for_nonrefreshing_access(self):
        self.db.execute("ALTER TABLE user_sessions ADD COLUMN access_expires_at TEXT")
        invite = self.invites.create(["movies"])
        session = self.invites.register(invite["token"], "alice", "password123")
        self.assertEqual(
            self.db.execute("SELECT access_expires_at,expires_at FROM user_sessions"),
            [(session["sessionExpiresAt"], session["sessionExpiresAt"])],
        )

    def test_registration_assigns_libraries_and_consumes_finite_invite(self):
        created = self.invites.create(["movies"], max_uses=1, expires_in_seconds=None)
        self.assertTrue(self.invites.validate(created["token"]))

        result = self.invites.register(created["token"], "alice", "password123")

        self.assertEqual(result["user"]["username"], "alice")
        self.assertFalse(self.invites.validate(created["token"]))
        self.assertEqual(
            self.db.execute("SELECT library_id FROM user_library_access"),
            [("movies",)],
        )
        self.assertEqual(self.db.execute("SELECT used_uses FROM invites"), [(1,)])

    def test_unlimited_invite_can_register_multiple_accounts(self):
        created = self.invites.create([], max_uses=None, expires_in_seconds=None)

        self.invites.register(created["token"], "alice", "password123")
        self.invites.register(created["token"], "bob", "password123")

        self.assertTrue(self.invites.validate(created["token"]))
        self.assertEqual(self.db.execute("SELECT used_uses FROM invites"), [(2,)])

    def test_duplicate_username_does_not_consume_invite(self):
        created = self.invites.create([], max_uses=2, expires_in_seconds=None)
        self.invites.register(created["token"], "alice", "password123")

        with self.assertRaises(ValueError):
            self.invites.register(created["token"], "alice", "password456")

        self.assertEqual(self.db.execute("SELECT used_uses FROM invites"), [(1,)])
        self.assertTrue(self.invites.validate(created["token"]))

    def test_revocation_preserves_history_and_makes_invite_unusable(self):
        created = self.invites.create(["movies"], max_uses=1, expires_in_seconds=None)
        self.assertTrue(self.invites.validate(created["token"]))
        self.assertTrue(self.invites.delete(created["inviteId"]))
        self.assertFalse(self.invites.validate(created["token"]))
        with self.assertRaises(PermissionError):
            self.invites.register(created["token"], "alice", "password123")
        self.assertEqual(self.invites.list()[0]["status"], "revoked")
        self.assertTrue(self.invites.list()[0]["revokedAt"])
        self.assertEqual(len(self.db.execute("SELECT * FROM invites")), 1)
        self.assertEqual(self.invites.list()[0]["libraryIds"], ["movies"])
        revoked_at = self.invites.list()[0]["revokedAt"]
        self.assertTrue(self.invites.delete(created["inviteId"]))
        self.assertEqual(self.invites.list()[0]["revokedAt"], revoked_at)

    def test_expired_invite_is_not_usable(self):
        created = self.invites.create([], max_uses=1, expires_in_seconds=None)
        expired = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        self.db.execute("UPDATE invites SET expires_at=?", (expired,))
        self.assertFalse(self.invites.validate(created["token"]))
        self.assertEqual(self.invites.list()[0]["status"], "expired")

    def _race_revoke_and_register(self, first_operation):
        created = self.invites.create(["movies"], max_uses=1, expires_in_seconds=None)
        second_db = DatabaseHandler("sqlite", {}, self.path)
        self.addCleanup(second_db.close)
        second = Invite.__new__(Invite)
        second._db = second_db
        acquired = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        second_acquired = threading.Event()
        original_transaction = self.db.transaction
        original_second_transaction = second_db.transaction

        @contextmanager
        def held_transaction():
            with original_transaction() as cursor:
                acquired.set()
                if not release.wait(10):
                    raise TimeoutError("test did not release first transaction")
                yield cursor

        @contextmanager
        def contended_transaction():
            second_started.set()
            with original_second_transaction() as cursor:
                second_acquired.set()
                yield cursor

        self.db.transaction = held_transaction
        second_db.transaction = contended_transaction

        def revoke(invites):
            return invites.delete(created["inviteId"])

        def register(invites):
            try:
                return invites.register(created["token"], "race", "password123")
            except PermissionError:
                return None

        first, next_op = (
            (revoke, register) if first_operation == "revoke" else (register, revoke)
        )

        def execute_second():
            return next_op(second)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(first, self.invites)
            self.assertTrue(acquired.wait(10))
            second_future = pool.submit(execute_second)
            try:
                self.assertTrue(second_started.wait(10))
                self.assertFalse(
                    second_acquired.wait(0.1), "writer must wait for first transaction"
                )
            finally:
                release.set()
            first_result = first_future.result(timeout=10)
            second_result = second_future.result(timeout=10)
        self.assertEqual(self.invites.list()[0]["status"], "revoked")
        self.assertFalse(self.invites.validate(created["token"]))
        if first_operation == "revoke":
            self.assertTrue(first_result)
            self.assertIsNone(second_result)
            self.assertEqual(self.db.execute("SELECT count(*) FROM users"), [(0,)])
            self.assertEqual(self.db.execute("SELECT used_uses FROM invites"), [(0,)])
        else:
            self.assertEqual(first_result["user"]["username"], "race")
            self.assertTrue(second_result)
            self.assertEqual(self.db.execute("SELECT count(*) FROM users"), [(1,)])
            self.assertEqual(self.db.execute("SELECT used_uses FROM invites"), [(1,)])
            self.assertEqual(
                self.db.execute("SELECT library_id FROM user_library_access"),
                [("movies",)],
            )

    def test_revoke_wins_when_it_acquires_the_writer_first(self):
        self._race_revoke_and_register("revoke")

    def test_registration_wins_when_it_acquires_the_writer_first(self):
        self._race_revoke_and_register("register")


if __name__ == "__main__":
    unittest.main()
