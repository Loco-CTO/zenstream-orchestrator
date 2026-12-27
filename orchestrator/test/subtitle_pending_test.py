import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

from app.database import DatabaseHandler
from app.subtitle_pending import SubtitlePendingWrites, subtitle_destination
from fastapi import HTTPException


class Database:
    def __init__(self, path):
        self.connection = sqlite3.connect(path)

    @contextmanager
    def transaction(self):
        with self.connection:
            yield self.connection.cursor()

    def write(self, query, parameters):
        with self.connection:
            self.connection.execute(query, parameters)


class SubtitlePendingTest(unittest.TestCase):
    def test_provider_download_uncertainty_expires_without_attributing_a_job(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            path = Path(directory) / "pending.sqlite"
            db = Database(path)
            stack.callback(db.connection.close)
            db.connection.execute(
                "CREATE TABLE subtitle_pending_writes (destination TEXT PRIMARY KEY, "
                "operation_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, "
                "state TEXT NOT NULL, created_at INTEGER NOT NULL, metadata TEXT NOT NULL DEFAULT '{}')"
            )
            db.connection.execute(
                "CREATE TABLE subtitle_write_history (operation_id TEXT PRIMARY KEY, "
                "entity_id TEXT NOT NULL, source_id TEXT NOT NULL, outcome TEXT NOT NULL, finished_at INTEGER NOT NULL)"
            )
            pending = SubtitlePendingWrites(db)
            operation = pending.reserve("directory-a", "download")
            pending.submitted(operation, {"entityId": "item", "sourceId": "source"})
            metadata = db.connection.execute(
                "SELECT metadata FROM subtitle_pending_writes WHERE operation_id = ?",
                (operation,),
            ).fetchone()[0]
            submitted_at = json.loads(metadata)["submittedAt"]
            db.connection.close()

            restarted = Database(path)
            stack.callback(restarted.connection.close)
            pending = SubtitlePendingWrites(restarted)
            self.assertEqual(pending.recover_expired(submitted_at + 899), [])
            self.assertIsInstance(pending.reserve("directory-b", "download"), str)
            self.assertEqual(
                pending.recover_expired(submitted_at + 900), [("item", "source")]
            )
            self.assertIsInstance(pending.reserve("directory-a", "download"), str)
            self.assertEqual(
                restarted.connection.execute(
                    "SELECT outcome FROM subtitle_write_history WHERE operation_id = ?",
                    (operation,),
                ).fetchone(),
                ("unconfirmed",),
            )

    def test_provider_downloads_on_different_destinations_do_not_block_each_other(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            path = Path(directory) / "pending.sqlite"
            first = DatabaseHandler("sqlite", {}, str(path))
            second = DatabaseHandler("sqlite", {}, str(path))
            stack.callback(first.close)
            stack.callback(second.close)
            first.write(
                "CREATE TABLE subtitle_pending_writes (destination TEXT PRIMARY KEY, "
                "operation_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, "
                "state TEXT NOT NULL, created_at INTEGER NOT NULL, metadata TEXT NOT NULL DEFAULT '{}')"
            )
            barrier = threading.Barrier(2)

            def reserve(db, destination):
                barrier.wait(timeout=5)
                try:
                    return SubtitlePendingWrites(db).reserve(destination, "download")
                except HTTPException as error:
                    return error.status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(
                    pool.map(lambda pair: reserve(*pair), [(first, "a"), (second, "b")])
                )
            self.assertEqual(sum(isinstance(result, str) for result in results), 2)
            self.assertEqual(
                first.read_execute("SELECT COUNT(*) FROM subtitle_pending_writes"),
                [(2,)],
            )
            # An upload to an unrelated destination has a unique Bazarr job name.
            self.assertIsInstance(
                SubtitlePendingWrites(first).reserve("c", "upload"), str
            )

    def test_submission_survives_restart_and_blocks_competing_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pending.sqlite"
            db = Database(path)
            db.connection.execute(
                "CREATE TABLE subtitle_pending_writes (destination TEXT PRIMARY KEY, "
                "operation_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, "
                "state TEXT NOT NULL, created_at INTEGER NOT NULL, metadata TEXT NOT NULL DEFAULT '{}')"
            )
            pending = SubtitlePendingWrites(db)
            operation = pending.reserve("directory", "upload")
            pending.submitted(operation)
            pending.release_before_submission(operation)
            db.connection.close()
            restarted = Database(path)
            with self.assertRaises(HTTPException) as conflict:
                SubtitlePendingWrites(restarted).reserve("directory", "download")
            self.assertEqual(conflict.exception.status_code, 409)
            restarted.connection.close()

    def test_pre_submission_failure_releases_reservation(self):
        db = Database(":memory:")
        db.connection.execute(
            "CREATE TABLE subtitle_pending_writes (destination TEXT PRIMARY KEY, "
            "operation_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, "
            "state TEXT NOT NULL, created_at INTEGER NOT NULL, metadata TEXT NOT NULL DEFAULT '{}')"
        )
        pending = SubtitlePendingWrites(db)
        operation = pending.reserve("directory", "upload")
        pending.release_before_submission(operation)
        self.assertNotEqual(operation, pending.reserve("directory", "download"))
        db.connection.close()

    def test_expired_pre_submission_reservation_is_safe_to_recover(self):
        db = Database(":memory:")
        db.connection.execute(
            "CREATE TABLE subtitle_pending_writes (destination TEXT PRIMARY KEY, "
            "operation_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, "
            "state TEXT NOT NULL, created_at INTEGER NOT NULL, metadata TEXT NOT NULL DEFAULT '{}')"
        )
        db.connection.execute(
            "CREATE TABLE subtitle_write_history (operation_id TEXT PRIMARY KEY, "
            "entity_id TEXT NOT NULL, source_id TEXT NOT NULL, outcome TEXT NOT NULL, finished_at INTEGER NOT NULL)"
        )
        pending = SubtitlePendingWrites(db)
        old = pending.reserve("directory", "download")
        db.connection.execute(
            "UPDATE subtitle_pending_writes SET created_at=1 WHERE operation_id=?",
            (old,),
        )
        replacement = pending.reserve("directory", "download")
        self.assertNotEqual(old, replacement)
        self.assertEqual(
            db.connection.execute(
                "SELECT operation_id,state FROM subtitle_pending_writes"
            ).fetchall(),
            [(replacement, "reserved")],
        )
        db.connection.close()

    def test_destination_rejects_parent_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            target = SimpleNamespace(
                library_directory=directory, relative_path="../other.mkv"
            )
            with self.assertRaises(HTTPException):
                subtitle_destination(target)


if __name__ == "__main__":
    unittest.main()
