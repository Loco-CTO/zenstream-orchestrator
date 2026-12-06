import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from app.catalog import Catalog
from app.config import Config
from app.database import DatabaseHandler
from app.library import EmptyMediaScanHeld, LibraryScanner, LibraryStore
from app.library_cleanup import cleanup_library
from app.models.account import Account

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class LibraryEmptyScanTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary) / "media"
        self.root.mkdir()
        database_path = self.root.parent / "orchestrator.db"
        migrations = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
        migrations.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        migrations.set_main_option(
            "sqlalchemy.url", f"sqlite:///{database_path.as_posix()}"
        )
        command.upgrade(migrations, "head")
        self.db = DatabaseHandler("sqlite", {}, db_file=str(database_path))
        self.addCleanup(self.db.close)
        self.enterContext(
            patch.object(Config, "_instance", SimpleNamespace(database=self.db))
        )
        self.enterContext(
            patch(
                "requests.sessions.Session.request",
                side_effect=AssertionError("no provider network"),
            )
        )
        self.enterContext(patch.dict("os.environ", {"METADATA_PATH": temporary}))
        self.store = LibraryStore()
        self.lib = self.store.create("Fixture", "movies", str(self.root), False)["id"]
        self.user = Account().create("fixture", "fixture-password")["id"]
        self.db.execute(
            "INSERT INTO user_library_access(user_id,library_id,created_at) VALUES(?,?,?)",
            (self.user, self.lib, "2026-01-01T00:00:00+00:00"),
        )
        self.catalog = Catalog()

    def _movie(self, name):
        path = self.root / name / f"{name}.mkv"
        path.parent.mkdir()
        path.write_bytes(name.encode())
        return path

    def _scan(self, targets=None, *, held=False):
        job = self.store.create_job(
            self.lib, "scan" if targets is None else "reconcile"
        )
        scanner = LibraryScanner(self.store)
        if held:
            with self.assertRaisesRegex(EmptyMediaScanHeld, "Check the media mount"):
                scanner.scan(self.lib, job["id"], targets=targets)
            self.assertEqual(self.store.job(job["id"])["state"], "failed")
            library = self.store.get(self.lib)
            self.assertEqual(library["scanState"], "error")
            self.assertIn("saved state were kept", library["scanError"])
        else:
            scanner.scan(self.lib, job["id"], targets=targets)
            self.assertEqual(self.store.job(job["id"])["state"], "completed")
            self.assertEqual(self.store.get(self.lib)["scanState"], "ready")

    def _items(self):
        return dict(
            self.db.execute(
                "SELECT relative_path,id FROM library_entities WHERE library_id=?",
                (self.lib,),
            )
        )

    def test_wrong_empty_root_and_targeted_retries_keep_state_until_remount(self):
        self._movie("Alpha")
        self._movie("Beta")
        self._scan()
        before = self._items()
        alpha = before["Alpha"]
        self.catalog.update_state(
            self.user,
            alpha,
            {"favorite": True, "positionSeconds": 17, "durationSeconds": 60},
        )

        original = self.root.with_name("original-media")
        self.root.rename(original)
        self.root.mkdir()
        self._scan(held=True)  # Missing-path cleanup.
        (self.root / "Alpha").mkdir()  # No playable movie, despite an existing folder.
        self._scan({"Alpha"}, held=True)  # Rejected-root cleanup.
        self._scan(
            {"Beta"}, held=True
        )  # Other stale DB rows are not proof of a valid mount.
        self.assertEqual(self._items(), before)

        shutil.rmtree(self.root)
        original.rename(self.root)
        self._scan()
        self.assertEqual(self._items(), before)
        state = self.catalog.items_by_ids(self.user, [alpha], "en")[0]["userState"]
        self.assertTrue(state["favorite"])
        self.assertEqual(state["positionSeconds"], 17)

    def test_normal_reconcile_prunes_deleted_item_when_other_media_is_present(self):
        alpha = self._movie("Alpha")
        self._movie("Beta")
        self._scan()
        before = self._items()
        alpha.unlink()
        self._scan({"Alpha"})
        self.assertEqual(self._items(), {"Beta": before["Beta"]})

    def test_empty_initial_scan_and_explicit_library_deletion_still_work(self):
        self._scan()
        self.assertEqual(self._items(), {})
        file = self._movie("Alpha")
        self._scan()
        self.assertTrue(cleanup_library(self.db, self.lib))
        self.assertIsNone(self.store.get(self.lib))
        self.assertTrue(file.is_file())
