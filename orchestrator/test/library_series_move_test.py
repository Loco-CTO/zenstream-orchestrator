import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream import client_routes
from app.catalog import Catalog
from app.config import Config
from app.database import DatabaseHandler
from app.ffmpeg_supervisor import run_ffmpeg
from app.library import EmptyMediaScanHeld, LibraryScanner, LibraryStore
from app.models.account import Account
from app.playback import PlaybackManager, ffmpeg_path, ffprobe_path
from app.providers import MetadataService, ProviderError
from fastapi import FastAPI
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class LibrarySeriesMoveTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.root = root / "tv"
        self.root.mkdir()
        database_path = root / "orchestrator.db"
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
            patch.object(
                MetadataService,
                "resolve_inventory_entity",
                side_effect=ProviderError("provider unavailable in the move fixture"),
            )
        )
        self.enterContext(
            patch.object(
                MetadataService,
                "series_child_ids",
                side_effect=ProviderError("provider unavailable in the move fixture"),
            )
        )
        self.enterContext(
            patch(
                "requests.sessions.Session.request",
                side_effect=AssertionError("no provider network"),
            )
        )
        self.enterContext(
            patch.dict("os.environ", {"SECRET_KEY": "series-move-fixture-only"})
        )
        self.store = LibraryStore()
        self.library_id = self.store.create(
            "Shows", "tv_series", str(self.root), False
        )["id"]
        accounts = Account()
        self.user_id = accounts.create("fixture", "fixture-password")["id"]
        self.db.execute(
            "INSERT INTO user_library_access(user_id,library_id,created_at) VALUES(?,?,?)",
            (self.user_id, self.library_id, "2026-01-01T00:00:00+00:00"),
        )
        session = accounts.create_session(
            self.user_id,
            {"deviceId": "fixture", "deviceName": "Fixture", "deviceType": "web"},
        )
        self.catalog = Catalog()
        self.playback = PlaybackManager(db=self.db, catalog=self.catalog)
        self.enterContext(patch.object(client_routes, "catalog", self.catalog))
        self.enterContext(patch.object(client_routes, "media", self.playback))
        app = FastAPI()
        app.include_router(client_routes.router)
        self.client = TestClient(
            app, headers={"Authorization": f"Bearer {session['token']}"}
        )
        self.addCleanup(self.client.close)

    def _show(self, folder, *slots):
        for season, episode in slots:
            path = (
                self.root
                / folder
                / f"Season {season}"
                / f"Fixture S{season:02d}E{episode:02d}.mp4"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"synthetic content for {season}/{episode}".encode())

    def _scan(self, targets=None):
        job = self.store.create_job(self.library_id, "reconcile" if targets else "scan")
        LibraryScanner(self.store).scan(self.library_id, job["id"], targets=targets)
        self.assertEqual(self.store.job(job["id"])["state"], "completed")

    def _tree(self, folder):
        rows = self.db.execute(
            "SELECT id,relative_path,parent_id FROM library_entities WHERE library_id=? "
            "AND (relative_path=? OR relative_path LIKE ?)",
            (self.library_id, folder, f"{folder}/%"),
        )
        return {path.removeprefix(folder): (eid, parent) for eid, path, parent in rows}

    def _state(self, entity_id, **changes):
        url = f"/api/catalog/items/{entity_id}"
        if changes:
            response = self.client.patch(f"{url}/state", json=changes)
            self.assertEqual(response.status_code, 200, response.text)
        response = self.client.get(url, params={"language": "en"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["userState"]

    def _manual_match(self, series_id, tvdb_id):
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,'tvdb','series',?,1)",
            (series_id, tvdb_id),
        )
        self.db.execute(
            "UPDATE library_entities SET match_status='matched',match_confidence=1,match_method='manual' WHERE id=?",
            (series_id,),
        )

    def test_rename_preserves_full_tree_manual_match_and_public_state(self):
        self._show("Original", (1, 1), (2, 1))
        self._show("Neighbor", (1, 1))
        raw_path = self.root / "Original/Season 1/Fixture S01E01.mp4"
        if ffmpeg_path() and ffprobe_path():
            run_ffmpeg(
                [
                    ffmpeg_path(),
                    "-nostdin",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=96x64:r=24:d=2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(raw_path),
                ]
            )
        content = raw_path.read_bytes()
        sidecar = self.root / "Original/tvshow.nfo"
        sidecar.write_text(
            "<tvshow><title>Original title</title></tvshow>", encoding="utf-8"
        )
        self._scan()
        old_tree = self._tree("Original")
        neighbor = self._tree("Neighbor")
        series, _parent = old_tree[""]
        season, _parent = old_tree["/Season 1"]
        episode, _parent = old_tree["/Season 1/Fixture S01E01.mp4"]
        self._manual_match(series, "101")
        self.assertTrue(self._state(series, favorite=True)["favorite"])
        self.assertTrue(self._state(season, favorite=True)["favorite"])
        self.assertEqual(
            self._state(episode, positionSeconds=1, durationSeconds=2)[
                "positionSeconds"
            ],
            1,
        )
        files = self.db.execute(
            "SELECT id,quick_fingerprint FROM media_files WHERE entity_id=? AND role='media'",
            (episode,),
        )
        sources = self.db.execute(
            "SELECT id,media_file_id FROM media_sources WHERE entity_id=?", (episode,)
        )
        self.root.joinpath("Original").rename(self.root / "Renamed")
        self.root.joinpath("Renamed/tvshow.nfo").write_text(
            "<tvshow><title>Current title</title></tvshow>", encoding="utf-8"
        )
        self._scan({"Original", "Renamed", "Neighbor"})

        self.assertEqual(self._tree("Renamed"), old_tree)
        self.assertEqual(self._tree("Neighbor"), neighbor)
        self.assertFalse(self._tree("Original"))
        self.assertTrue(self._state(series)["favorite"])
        self.assertTrue(self._state(season)["favorite"])
        self.assertEqual(self._state(episode)["positionSeconds"], 1)
        self.assertEqual(
            self.db.execute(
                "SELECT provider_id FROM entity_provider_ids WHERE entity_id=? AND provider='tvdb'",
                (series,),
            ),
            [("101",)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT match_method FROM library_entities WHERE id=?", (series,)
            ),
            [("manual",)],
        )
        self.assertEqual(
            self.catalog.item(self.user_id, series, "en")["metadata"]["title"],
            "Current title",
        )
        self.assertEqual(
            self.db.execute(
                "SELECT provider_id FROM metadata_cache WHERE provider='local' AND entity_type='series'",
            ),
            [(series,)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT id,quick_fingerprint FROM media_files WHERE entity_id=? AND role='media'",
                (episode,),
            ),
            files,
        )
        self.assertEqual(
            self.db.execute(
                "SELECT id,media_file_id FROM media_sources WHERE entity_id=?",
                (episode,),
            ),
            sources,
        )
        if ffmpeg_path() and ffprobe_path():
            self.assertEqual(len(sources), 1)
            response = self.client.post(
                f"/api/playback/items/{episode}/negotiate",
                json={
                    "engine": "web",
                    "sourceId": sources[0][0],
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": [],
                    "directPlayOnly": True,
                    "device": {
                        "deviceId": "fixture",
                        "deviceName": "Fixture",
                        "deviceType": "web",
                    },
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            url = response.json()["url"]
            stream = self.client.get(url, headers={"Range": "bytes=0-32"})
            self.assertEqual(stream.status_code, 206)
            self.assertEqual(stream.content, content[:33])

    def test_does_not_merge_conflicting_provider_identity(self):
        self._show("Original", (1, 1))
        self._scan()
        old_series = self._tree("Original")[""][0]
        self._manual_match(old_series, "101")
        self.assertTrue(self._state(old_series, favorite=True)["favorite"])
        self.root.joinpath("Original").rename(self.root / "Renamed")
        self.root.joinpath("Renamed/tvshow.nfo").write_text(
            '<tvshow><uniqueid type="tvdb" default="true">202</uniqueid></tvshow>',
            encoding="utf-8",
        )
        self._scan({"Original", "Renamed"})
        new_series = self._tree("Renamed")[""][0]
        self.assertNotEqual(old_series, new_series)
        self.assertFalse(self._state(new_series)["favorite"])
        self.assertEqual(
            self.db.execute(
                "SELECT provider_id FROM entity_provider_ids WHERE entity_id=? AND provider='tvdb'",
                (new_series,),
            ),
            [("202",)],
        )

    def test_does_not_guess_between_two_identical_destinations(self):
        self._show("Original", (1, 1))
        self._show("Neighbor", (2, 1))
        self._scan()
        old = self._tree("Original")
        self._state(old[""][0], favorite=True)
        shutil.copytree(self.root / "Original", self.root / "Copy")
        self.root.joinpath("Original").rename(self.root / "Renamed")
        targets = {"Original", "Renamed", "Copy"}
        # Neither copy uniquely identifies the original. With no other
        # indexed episode available, the scan must preserve the old tree.
        neighbor = self.root / "Neighbor"
        hidden = self.root.parent / "hidden"
        neighbor.rename(hidden)
        with self.assertRaisesRegex(EmptyMediaScanHeld, "Check the media mount"):
            self._scan(targets)
        self.assertEqual(self._tree("Original"), old)
        self.assertTrue(self._state(old[""][0])["favorite"])
        self.assertFalse(self._tree("Copy"))
        self.assertFalse(self._tree("Renamed"))

        hidden.rename(neighbor)
        self._scan(targets)

        first = self._tree("Renamed")[""][0]
        second = self._tree("Copy")[""][0]
        self.assertEqual(len({old[""][0], first, second}), 3)
        self.assertFalse(self._state(first)["favorite"])
        self.assertFalse(self._state(second)["favorite"])

    def test_does_not_merge_when_an_episode_has_been_replaced(self):
        self._show("Original", (1, 1), (1, 2))
        self._scan()
        old = self._tree("Original")
        self._state(old[""][0], favorite=True)
        self.root.joinpath("Original").rename(self.root / "Renamed")
        self.root.joinpath("Renamed/Season 1/Fixture S01E02.mp4").write_bytes(
            b"changed file"
        )
        self._scan({"Original", "Renamed"})
        new = self._tree("Renamed")
        self.assertNotEqual(old[""][0], new[""][0])
        self.assertFalse(self._state(new[""][0])["favorite"])
        self.assertEqual(
            old["/Season 1/Fixture S01E01.mp4"][0],
            new["/Season 1/Fixture S01E01.mp4"][0],
        )
