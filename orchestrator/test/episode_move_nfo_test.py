import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.catalog import Catalog
from app.config import Config
from app.library import LibraryScanner, LibraryStore
from app.models.account import Account


class EpisodeMoveNfoTest(unittest.TestCase):
    def test_move_adopts_edited_local_fields_without_changing_stable_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            scratch = Path(folder)
            with (
                patch.object(Config, "_instance", None),
                patch.dict("os.environ", {"METADATA_PATH": str(scratch / "data")}),
                patch("app.models.admin.Admin.bootstrap", return_value=None),
                patch(
                    "requests.sessions.Session.request",
                    side_effect=AssertionError("External requests are not allowed"),
                ),
                patch("app.jobs.scheduler.enqueue_trickplay_extraction"),
            ):
                database = Config().database
                try:
                    self._check_episode_move(scratch / "Library", database)
                finally:
                    database.close()

    def _check_episode_move(self, root, db):
        original = root / "Original"
        original.mkdir(parents=True)

        def add_episode(path, number, title, content, provider_id=None):
            filename = f"Fixture S01E{number:02d}"
            (path / f"{filename}.mp4").write_bytes(content)
            self._write_nfo(path / f"{filename}.nfo", title, provider_id)

        add_episode(original, 1, "Original Caption", b"first video", 120)
        add_episode(original, 2, "Stable Neighbor", b"second video")
        (original / "Fixture S01E01.en.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8"
        )
        other = root / "Other"
        other.mkdir()
        add_episode(other, 3, "Unrelated Episode", b"different video")

        store = LibraryStore()
        catalog = Catalog()
        library = store.create("TV", "tv_series", str(root), watch_enabled=False)["id"]
        user = Account().create("scanner-episode-test", "a-test-password")["id"]
        db.execute(
            "INSERT INTO user_library_access(user_id,library_id,created_at) "
            "VALUES(?,?,CURRENT_TIMESTAMP)",
            (user, library),
        )

        def scan(targets=None):
            job = store.create_job(library, "scan" if targets is None else "reconcile")
            LibraryScanner(store).scan(library, job["id"], targets=targets)
            self.assertEqual(store.job(job["id"])["state"], "completed")

        def episodes():
            return {
                number: entity_id
                for number, entity_id in db.execute(
                    "SELECT episode_number,id FROM library_entities "
                    "WHERE library_id=? AND entity_type='episode'",
                    (library,),
                )
            }

        def title(entity_id):
            return catalog.metadata(user, entity_id, "en", include_credits=True)[
                "metadata"
            ]["title"]

        def episode_nfos():
            return {
                provider_id: (fetched_at, json.loads(payload))
                for provider_id, fetched_at, payload in db.execute(
                    "SELECT provider_id,fetched_at,payload FROM metadata_cache "
                    "WHERE provider='local' AND entity_type='episode' AND locale=''"
                )
            }

        scan()
        before = episodes()
        first, second, unrelated = (before[i] for i in (1, 2, 3))
        self.assertEqual(title(first), "Original Caption")
        before_nfos = episode_nfos()
        catalog.update_state(user, first, {"favorite": True})
        db.execute(
            "UPDATE library_entities SET match_method='manual' WHERE id=?", (first,)
        )
        files_query = "SELECT role,id FROM media_files WHERE entity_id=? ORDER BY role"
        initial_files = db.execute(files_query, (first,))

        moved = root / "Moved"
        original.rename(moved)
        self._write_nfo(moved / "Fixture S01E01.nfo", "Revised Caption", 999)
        # An edit outside the watcher target must not be published by this job.
        self._write_nfo(other / "Fixture S01E03.nfo", "Out of Scope Edit")
        scan({"Original", "Moved"})

        self.assertEqual(episodes(), before)
        self.assertEqual(title(first), "Revised Caption")
        self.assertEqual(title(second), "Stable Neighbor")
        self.assertEqual(title(unrelated), "Unrelated Episode")
        self.assertTrue(catalog.item(user, first, "en")["userState"]["favorite"])
        self.assertEqual(db.execute(files_query, (first,)), initial_files)
        self.assertEqual(
            db.execute(
                "SELECT provider_id FROM entity_provider_ids "
                "WHERE entity_id=? AND provider='tvdb'",
                (first,),
            ),
            [("120",)],
        )
        self.assertEqual(
            db.execute(
                "SELECT match_method FROM library_entities WHERE id=?", (first,)
            ),
            [("manual",)],
        )
        nfos = episode_nfos()
        self.assertEqual(set(nfos), {first, second, unrelated})
        self.assertEqual(nfos[first][1]["providerId"], first)
        self.assertEqual(nfos[first][1]["title"], "Revised Caption")
        self.assertNotIn("999", {identity["id"] for identity in nfos[first][1]["ids"]})
        self.assertEqual(nfos[second], before_nfos[second])
        self.assertEqual(nfos[unrelated], before_nfos[unrelated])
        self.assertCountEqual(
            db.execute(
                "SELECT entity_id,title FROM catalog_search "
                "WHERE locale='en' AND entity_id IN (?,?,?)",
                (first, second, unrelated),
            ),
            [
                (first, "Revised Caption"),
                (second, "Stable Neighbor"),
                (unrelated, "Unrelated Episode"),
            ],
        )
        self.assertEqual(
            db.execute(
                "SELECT l.entity_id FROM catalog_search_row_lookup l "
                "LEFT JOIN library_entities e ON e.id=l.entity_id WHERE e.id IS NULL"
            ),
            [],
        )

    @staticmethod
    def _write_nfo(path, title, provider_id=None):
        identity = (
            f"<uniqueid type='tvdb'>{provider_id}</uniqueid>" if provider_id else ""
        )
        path.write_text(
            f"<episodedetails><title>{title}</title>{identity}</episodedetails>",
            encoding="utf-8",
        )
