import asyncio
import os
import sqlite3
import stat
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from api.zenstream import application_routes
from app import storage_overview as storage
from app.models.account import Account
from fastapi import FastAPI
from fastapi.testclient import TestClient


class StorageMeasurementTest(unittest.TestCase):
    def test_measures_and_persists_only_managed_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            fixtures = {
                "movies/movie.mp4": 113,
                "data/orchestrator.db": 17,
                "data/orchestrator.db-wal": 5,
                "data/orchestrator.db.pre-20261126-shm": 13,
                "data/subtitle-cache/subtitle.vtt": 7,
                "data/metadata-cache/images/poster.webp": 11,
                "data/artwork-variant-cache/poster.webp": 19,
                "data/avatar-cache/user-id/version.webp": 17,
                "data/trickplay-cache/sheet.webp": 23,
                "temp/transcodes/session/segment.ts": 29,
                "data/offline-prepared-cache/bundle.zip": 31,
                "data/lumi/models/model/weights.gguf": 37,
            }
            for relative, size in fixtures.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bytes(size))
            db = SimpleNamespace(db_file=str(data / "orchestrator.db"))
            with (
                patch.dict(os.environ, {"METADATA_PATH": str(data)}),
                patch.object(
                    storage,
                    "transcode_directory",
                    return_value=root / "temp/transcodes",
                ),
                patch.object(storage.lumi_host, "data_directory", data / "lumi"),
            ):
                result = storage._measure_and_save_caches(db)
            self.assertEqual(storage._read_snapshot(Path(db.db_file)), result)

        self.assertEqual(
            [
                (entry.category, entry.bytes, entry.unreadablePaths)
                for entry in result.categories
            ],
            [
                ("metadata", 42, 0),
                ("artwork", 47, 0),
                ("trickplay", 23, 0),
                ("transcodes", 29, 0),
                ("offline", 31, 0),
                ("lumi", 37, 0),
            ],
        )

    def test_file_identity_counts_hard_links_once(self):
        info = os.stat_result((stat.S_IFREG, 42, 7, 2, 0, 0, 113, 0, 0, 0))
        walk = storage._StorageWalk()
        self.assertEqual(walk.file_size(info), 113)
        self.assertEqual(walk.file_size(info), 0)

    def test_continues_after_a_directory_becomes_unreadable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "locked").mkdir()
            (root / "visible.webm").write_bytes(b"video")
            real_scandir = os.scandir

            def scandir(path):
                if path == root / "locked":
                    raise PermissionError(path)
                return real_scandir(path)

            with patch.object(storage.os, "scandir", side_effect=scandir):
                result = storage._StorageWalk().measure("artwork", [root])
            self.assertEqual((result.bytes, result.unreadablePaths), (5, 1))

    def test_catalogue_sums_tracked_files_and_deduplicates_overlapping_roots(self):
        with sqlite3.connect(":memory:") as connection:
            connection.executescript("""
                CREATE TABLE libraries (id TEXT, type TEXT, directory TEXT);
                CREATE TABLE library_entities (id TEXT, library_id TEXT);
                CREATE TABLE media_files (entity_id TEXT, relative_path TEXT, size INTEGER);
                INSERT INTO libraries VALUES
                    ('tv', 'tv_series', '/library/'),
                    ('nested', 'tv_series', '/library/show'),
                    ('music', 'music', '/music'),
                    ('group', 'collection', '/ignored'),
                    ('empty', 'music', ''),
                    ('unset', 'music', NULL);
                INSERT INTO library_entities VALUES
                    ('episode', 'tv'), ('same_episode', 'nested'),
                    ('track', 'music'), ('collection_item', 'group'),
                    ('unconfigured', 'unset');
                INSERT INTO media_files VALUES
                    ('episode', 'show/episode.mkv', 101),
                    ('episode', 'show/episode.srt', 4),
                    ('same_episode', 'episode.mkv', 101),
                    ('track', 'track.flac', 47),
                    ('collection_item', 'something.mkv', 999),
                    ('unconfigured', 'untitled.flac', 999);
            """)
            db = SimpleNamespace(
                db_file="/server/metadata/orchestrator.db",
                execute=lambda query: connection.execute(query).fetchall(),
            )
            with (
                patch.object(
                    storage.Path,
                    "stat",
                    side_effect=AssertionError("unexpected disk probe"),
                ),
                patch.object(
                    storage, "transcode_directory", return_value=Path("/temp")
                ),
                patch.object(storage.lumi_host, "data_directory", Path("/lumi")),
            ):
                total, roots = storage._catalogue_storage(db)

        self.assertEqual(total, 152)
        self.assertCountEqual(
            roots,
            map(
                Path,
                [
                    "/library",
                    "/library/show",
                    "/music",
                    "/server/metadata",
                    "/temp",
                    "/lumi",
                ],
            ),
        )

    @unittest.skipUnless(os.name == "nt", "Windows UNC shares")
    def test_reports_unc_share_capacity_and_preserves_unavailable_share(self):
        path = Path(r"\\server\share\library")
        share = Path(r"\\server\share")
        usage = SimpleNamespace(free=86, total=100)
        with patch.object(storage.shutil, "disk_usage", return_value=usage) as probe:
            volume = storage._measure_volume(path)
        probe.assert_called_once_with(share)
        self.assertEqual(
            volume, storage.VolumeUsage(path=str(share), freeBytes=86, totalBytes=100)
        )

        with patch.object(storage.shutil, "disk_usage", side_effect=OSError):
            volume = storage._measure_volume(path)
        self.assertEqual(volume, storage.VolumeUsage(path=str(share)))


class StorageSnapshotTest(unittest.IsolatedAsyncioTestCase):
    async def test_catalogue_and_available_volumes_load_while_background_work_is_pending(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "orchestrator.db"
            db = SimpleNamespace(db_file=str(database))
            quick = root / "local"
            slow = root / "slow-share"
            cache_ready = asyncio.Event()
            share_ready = asyncio.Event()
            cache_calls = 0
            saved = storage.CacheSnapshot(
                measuredAt=datetime.now(UTC),
                categories=[
                    storage.StorageUsage(
                        category="artwork", bytes=25, unreadablePaths=0
                    )
                ],
            )

            async def measure_caches(self, db):
                nonlocal cache_calls
                cache_calls += 1
                await cache_ready.wait()
                self.snapshot = saved.model_copy(
                    update={
                        "categories": [
                            saved.categories[0].model_copy(update={"bytes": 50})
                        ]
                    }
                )

            async def to_thread(function, path):
                self.assertIs(function, storage._measure_volume)
                if path == slow:
                    await share_ready.wait()
                return storage.VolumeUsage(path=str(root), freeBytes=10, totalBytes=20)

            async def run_control(function, *args):
                return function(*args)

            with (
                patch.object(
                    storage, "LibraryStore", return_value=SimpleNamespace(db=db)
                ),
                patch.object(storage, "run_control", run_control),
                patch.object(
                    storage, "_catalogue_storage", return_value=(123, (quick, slow))
                ),
                patch.object(storage, "_read_snapshot", return_value=saved),
                patch.object(storage, "_measurements", {}),
                patch.object(
                    storage._StorageMeasurements, "measure_caches", measure_caches
                ),
                patch.object(storage.asyncio, "to_thread", to_thread),
            ):
                first = await storage.storage_overview(False)
                self.assertEqual(first.totalBytes, 148)
                self.assertEqual(first.cacheStatus, "ready")
                self.assertEqual(first.volumeStatus, "pending")

                state = storage._measurements[database]
                state.cache_refresh.finished -= storage._REFRESH_INTERVAL_SECONDS
                refresh = await storage.storage_overview(True)
                self.assertEqual(refresh.totalBytes, 148)
                self.assertEqual(refresh.cacheStatus, "pending")
                self.assertEqual(cache_calls, 0)

                await asyncio.sleep(0)
                await asyncio.sleep(0)
                during = await storage.storage_overview(True)
                self.assertEqual(cache_calls, 1)
                self.assertEqual(during.cacheMeasuredAt, saved.measuredAt)
                self.assertEqual(
                    during.volumes,
                    [storage.VolumeUsage(path=str(root), freeBytes=10, totalBytes=20)],
                )
                self.assertEqual(during.volumeStatus, "pending")

                state.cache_refresh.started -= storage._DELAYED_SECONDS
                self.assertEqual(
                    (await storage.storage_overview(False)).cacheStatus, "delayed"
                )

                cache_ready.set()
                share_ready.set()
                await asyncio.gather(
                    state.cache_refresh.task, state.volume_refresh.task
                )
                completed = await storage.storage_overview(False)
                self.assertEqual(completed.totalBytes, 173)
                self.assertEqual(completed.cacheStatus, "ready")
                self.assertEqual(completed.volumeStatus, "ready")
                self.assertEqual(len(completed.volumes), 1)

    async def test_failed_refresh_keeps_the_last_snapshot(self):
        root = Path("/server/metadata/orchestrator.db")
        db = SimpleNamespace(db_file=str(root))
        saved = storage.CacheSnapshot(
            measuredAt=datetime.now(UTC),
            categories=[
                storage.StorageUsage(category="artwork", bytes=25, unreadablePaths=0)
            ],
        )
        state = storage._StorageMeasurements(snapshot=saved)
        with (
            patch.object(storage, "LibraryStore", return_value=SimpleNamespace(db=db)),
            patch.object(storage, "run_control", return_value=(123, ())),
            patch.object(storage, "_measurements", {root: state}),
            patch.object(
                storage,
                "_measure_and_save_caches",
                side_effect=OSError("disk unavailable"),
            ),
        ):
            await storage.storage_overview(True)
            await asyncio.gather(state.cache_refresh.task, state.volume_refresh.task)
            result = await storage.storage_overview(False)
        self.assertEqual(result.cacheStatus, "failed")
        self.assertEqual(result.cacheMeasuredAt, saved.measuredAt)
        self.assertEqual(result.totalBytes, 148)


class StorageRouteTest(unittest.TestCase):
    def test_admin_authentication_and_media_response_during_background_measurement(
        self,
    ):
        app = FastAPI()
        app.include_router(application_routes.router)
        pending = storage.StorageOverview(
            measuredAt=datetime.now(UTC),
            totalBytes=75,
            categories=[
                storage.StorageUsage(category="media", bytes=75, unreadablePaths=0)
            ],
        )
        with (
            TestClient(app, base_url="https://testserver") as client,
            patch.object(
                application_routes, "storage_overview", return_value=pending
            ) as overview,
            patch.object(Account, "authenticate_token") as resolve,
            patch.object(Account, "role_for_user", return_value="admin"),
        ):
            resolve.side_effect = lambda token: (
                {"id": "admin-id", "username": "admin"}
                if token == "test-session"
                else None
            )
            self.assertEqual(client.get("/api/admin/storage").status_code, 401)
            client.cookies.set("zenstream-admin-session", "test-session")
            self.assertEqual(
                client.get(
                    "/api/admin/storage",
                    headers={"Username": "admin", "TOKEN": "test-session"},
                ).status_code,
                401,
            )
            resolve.assert_called_with(None)
            overview.assert_not_called()
            client.cookies.set("__Host-zenstream-session", "test-session")
            response = client.get("/api/admin/storage?includePending=true&refresh=true")
            compatibility = client.get("/api/admin/storage")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.json()["totalBytes"], 75)
            self.assertEqual(response.json()["cacheStatus"], "pending")
            self.assertEqual(response.json()["volumeStatus"], "pending")
            self.assertEqual(compatibility.status_code, 202)
            self.assertEqual(compatibility.headers["Retry-After"], "2")
            self.assertEqual(
                [call.args for call in overview.await_args_list], [(True,), (False,)]
            )
