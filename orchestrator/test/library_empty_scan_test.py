import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from app.catalog import Catalog
from app.config import Config
from app.database import DatabaseHandler
from app.jobs import JobScheduler, MusicCatalogRepairJob
from app.library import EmptyMediaScanHeld, LibraryRuntime, LibraryScanner, LibraryStore
from app.library_cleanup import cleanup_library
from app.models.account import Account
from app.playlists import PlaylistService

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class LibraryEmptyScanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = (
            Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "template.db"
        )
        migrations = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
        migrations.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        migrations.set_main_option(
            "sqlalchemy.url", f"sqlite:///{cls.template.as_posix()}"
        )
        command.upgrade(migrations, "head")

    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary) / "media"
        self.root.mkdir()
        database_path = self.root.parent / "orchestrator.db"
        shutil.copyfile(self.template, database_path)
        self.enterContext(patch("app.playback.PlaybackManager"))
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

    def _media(self, path, source):
        if shutil.which("ffmpeg"):
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    source,
                    "-t",
                    "1",
                    str(path),
                ],
                check=True,
            )
        else:
            path.write_bytes(source.encode())

    def _movie(self, name):
        path = self.root / name / f"{name}.mkv"
        path.parent.mkdir()
        self._media(path, f"color=c=0x{sum(name.encode()):06x}:s=64x64")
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

    def _restore_on_wrong_mount(self):
        restored = self.root.parent / "restored.db"
        with closing(sqlite3.connect(restored)) as backup:
            self.db.connection.backup(backup)
        self.db.close()
        self.db = DatabaseHandler("sqlite", {}, db_file=str(restored))
        self.addCleanup(self.db.close)
        Config._instance.database = self.db
        self.store = LibraryStore()
        self.catalog = Catalog()
        original = self.root.with_name("original-media")
        self.root.rename(original)
        self.root.mkdir()
        return original

    def _execute_scan(self, runtime, job_id):
        runtime._cancel_events[job_id] = threading.Event()
        runtime._execute_job(job_id, self.lib, "scan")
        job = runtime.store.job(job_id)
        self.assertEqual(job["state"], "failed")
        self.assertIn("Check the media mount", job["error"])
        return job

    def _save_startup(self):
        scheduler = JobScheduler(LibraryRuntime())
        definition = scheduler.store.ensure_library(self.store.get(self.lib))
        scheduler.store.add_trigger(definition["id"], {"type": "startup"})

    def _run_startup(self):
        runtime = LibraryRuntime()
        scheduler = JobScheduler(runtime)
        # Dispatch synchronously so only the requested jobs run.
        with patch("app.jobs.threading.Thread.start"):
            scheduler.start()
        scheduler._schedule_due()
        [(job_id,)] = self.db.execute(
            "SELECT id FROM library_jobs WHERE library_id=? AND state='queued'",
            (self.lib,),
        )
        self._execute_scan(runtime, job_id)
        return scheduler

    def test_unrelated_movies_manual_and_saved_startup_scan(self):
        self._movie("Original")
        self._scan()
        before = self._items()
        movie = before["Original"]
        self.catalog.update_state(
            self.user,
            movie,
            {"favorite": True, "positionSeconds": 17, "durationSeconds": 60},
        )
        self._save_startup()
        original = self._restore_on_wrong_mount()
        self._movie("Unrelated")
        (self.root / "Original").mkdir()
        self._scan(held=True)
        self.assertEqual(self._items(), before)
        self._scan({"Unrelated", "Original"}, held=True)
        self._run_startup()
        self.assertEqual(self._items(), before)
        shutil.rmtree(self.root)
        original.rename(self.root)
        self._scan()
        self.assertEqual(self._items(), before)
        state = self.catalog.items_by_ids(self.user, [movie], "en")[0]["userState"]
        self.assertTrue(state["favorite"])
        self.assertEqual(state["positionSeconds"], 17)

    def test_pending_music_repair_preserves_playlist_on_wrong_mount(self):
        self.db.execute("UPDATE libraries SET type='music' WHERE id=?", (self.lib,))
        album = self.root / "Artist" / "Album"
        album.mkdir(parents=True)
        self._media(album / "First.mp3", "sine=frequency=440")
        self._scan()
        before = self._items()
        [(track,)] = self.db.execute(
            "SELECT id FROM library_entities WHERE entity_type='track'"
        )
        self.catalog.update_state(self.user, track, {"favorite": True})
        PlaylistService(self.catalog).create_playlist(
            self.user, "en", name="Saved", entity_id=track
        )
        entries = self.db.execute("SELECT * FROM user_playlist_items")
        self.assertTrue(entries)
        self._save_startup()
        original = self._restore_on_wrong_mount()
        other = self.root / "Artist" / "Different"
        other.mkdir(parents=True)
        self._media(other / "Other.mp3", "sine=frequency=880")
        self._scan(held=True)
        scheduler = self._run_startup()
        runtime = scheduler.library_runtime
        repair = scheduler.store.by_key("music_catalog_repair")
        [run] = scheduler.store.runs(repair["id"])
        self.assertEqual(run["state"], "queued")
        with (
            patch.object(runtime, "start"),
            patch.object(
                runtime,
                "wait_for_job",
                side_effect=lambda job_id, **kwargs: self._execute_scan(
                    runtime, job_id
                ),
            ),
        ):
            MusicCatalogRepairJob(scheduler.store, runtime).run(run["id"], repair)
        self.assertEqual(scheduler.store.runs(repair["id"])[0]["state"], "failed")
        self.assertIsNotNone(scheduler.store.definition(repair["id"])["nextRunAt"])
        self.assertEqual(self.db.execute("SELECT * FROM user_playlist_items"), entries)
        self.assertTrue(
            self.db.execute(
                "SELECT 1 FROM music_file_inventory WHERE entity_id=?", (track,)
            )
        )
        self.assertEqual(self._items(), before)
        shutil.rmtree(self.root)
        original.rename(self.root)
        self._scan()
        self.assertEqual(self._items(), before)
        self.assertEqual(self.db.execute("SELECT * FROM user_playlist_items"), entries)
        self.assertTrue(
            self.catalog.items_by_ids(self.user, [track], "en")[0]["userState"][
                "favorite"
            ]
        )

    def test_partial_movie_mount_holds_scans_and_admission_until_remount(self):
        self._movie("Alpha")
        self._movie("Beta")
        self._scan()
        before = self._items()
        movie = before["Beta"]
        self.catalog.update_state(
            self.user,
            movie,
            {"favorite": True, "positionSeconds": 17, "durationSeconds": 60},
        )
        self._save_startup()
        original = self._restore_on_wrong_mount()
        shutil.copytree(original / "Alpha", self.root / "Alpha")
        self._movie("Unrelated")

        # Watcher delivery may encounter the replacement before the full scan.
        self._scan({"Unrelated"}, held=True)
        self.assertEqual(self._items(), before)
        self._scan(held=True)
        self._run_startup()
        self._scan({"Beta", "Unrelated"}, held=True)
        self.assertEqual(self._items(), before)

        shutil.rmtree(self.root)
        original.rename(self.root)
        self._scan()
        self.assertEqual(self._items(), before)
        state = self.catalog.items_by_ids(self.user, [movie], "en")[0]["userState"]
        self.assertTrue(state["favorite"])
        self.assertEqual(state["positionSeconds"], 17)

    def test_unrelated_video_in_existing_movie_root_keeps_original_source(self):
        self._movie("Alpha")
        old_file = self._movie("Beta")
        self._scan()
        before = self._items()
        source = self.db.execute(
            "SELECT id,relative_path FROM media_files WHERE entity_id=? AND role='media'",
            (before["Beta"],),
        )
        original = self._restore_on_wrong_mount()
        shutil.copytree(original / "Alpha", self.root / "Alpha")
        replacement = old_file.parent / "Unrelated.mkv"
        replacement.parent.mkdir()
        self._media(replacement, "color=c=red:s=64x64")

        self._scan(held=True)
        self._scan({"Beta"}, held=True)
        self.assertEqual(self._items(), before)
        self.assertEqual(
            self.db.execute(
                "SELECT id,relative_path FROM media_files WHERE entity_id=? AND role='media'",
                (before["Beta"],),
            ),
            source,
        )
        shutil.rmtree(self.root)
        original.rename(self.root)
        self._scan()
        self.assertEqual(self._items(), before)

    def test_pending_music_repair_preserves_playlist_on_partial_mount(self):
        self.db.execute("UPDATE libraries SET type='music' WHERE id=?", (self.lib,))
        for artist, frequency in (("Healthy", 330), ("Missing", 440)):
            album = self.root / artist / "Album"
            album.mkdir(parents=True)
            self._media(album / "Track.mp3", f"sine=frequency={frequency}")
        self._scan()
        before = self._items()
        track = before["Missing/Album/Track.mp3"]
        self.catalog.update_state(self.user, track, {"favorite": True})
        PlaylistService(self.catalog).create_playlist(
            self.user, "en", name="Saved", entity_id=track
        )
        entries = self.db.execute("SELECT * FROM user_playlist_items")
        self._save_startup()
        original = self._restore_on_wrong_mount()
        shutil.copytree(original / "Healthy", self.root / "Healthy")
        replacement = self.root / "Missing" / "Other"
        replacement.mkdir(parents=True)
        self._media(replacement / "Different.mp3", "sine=frequency=880")

        self._scan(held=True)
        scheduler = self._run_startup()
        runtime = scheduler.library_runtime
        repair = scheduler.store.by_key("music_catalog_repair")
        [run] = scheduler.store.runs(repair["id"])
        self.assertEqual(run["state"], "queued")
        with (
            patch.object(runtime, "start"),
            patch.object(
                runtime,
                "wait_for_job",
                side_effect=lambda job_id, **kwargs: self._execute_scan(
                    runtime, job_id
                ),
            ),
        ):
            MusicCatalogRepairJob(scheduler.store, runtime).run(run["id"], repair)
        self.assertEqual(scheduler.store.runs(repair["id"])[0]["state"], "failed")
        self.assertEqual(self._items(), before)
        self.assertEqual(self.db.execute("SELECT * FROM user_playlist_items"), entries)

        shutil.rmtree(self.root)
        original.rename(self.root)
        self._scan()
        self.assertEqual(self._items(), before)
        self.assertEqual(self.db.execute("SELECT * FROM user_playlist_items"), entries)
        self.assertTrue(
            self.catalog.items_by_ids(self.user, [track], "en")[0]["userState"][
                "favorite"
            ]
        )

    def test_renaming_a_movie_source_in_place_can_match_its_fingerprint(self):
        movie = self._movie("Original")
        self._scan()
        before = self._items()
        renamed = movie.with_name("Renamed.mkv")
        movie.rename(renamed)
        self._scan()
        self.assertEqual(self._items(), before)
        [(path,)] = self.db.execute(
            "SELECT relative_path FROM media_files WHERE entity_id=? AND role='media'",
            (before["Original"],),
        )
        self.assertEqual(path, "Original/Renamed.mkv")

    def test_move_then_single_deletion(self):
        movie = self._movie("Alpha")
        self._scan()
        alpha = self._items()["Alpha"]
        movie.parent.rename(self.root / "Moved")
        self._scan()
        self.assertEqual(self._items(), {"Moved": alpha})
        beta = self._movie("Beta")
        self._scan()
        beta.unlink()
        self._scan()
        self.assertEqual(self._items(), {"Moved": alpha})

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
