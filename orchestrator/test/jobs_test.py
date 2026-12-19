import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.database import DatabaseHandler
from app.jobs import (
    CATALOG_EXCLUSIVE_KINDS,
    METADATA_UPGRADE_VERSION,
    AnalysisMaintenanceTimeout,
    JobScheduler,
    JobStore,
    JobTerminated,
    MetadataCleanupJob,
    MetadataMissingJob,
    MetadataUpgradeJob,
    _metadata_document_gaps,
    _metadata_upgrade_digest,
    _repair_missing_tv_child_identities,
)
from app.library import CatalogWorkCoordinator
from app.progress import PROGRESS_TOTAL, WholeJobProgress
from app.providers import ProviderError, ProviderNotFoundError


class DatabaseRollbackTest(unittest.TestCase):
    def test_failed_statement_rolls_back_connection_before_next_transaction(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        try:
            db.execute("CREATE TABLE parent (id TEXT PRIMARY KEY)")
            db.execute(
                "CREATE TABLE child (parent_id TEXT NOT NULL REFERENCES parent(id))"
            )
            with self.assertRaises(Exception):
                db.execute("INSERT INTO child VALUES('missing')")
            with db.transaction() as cursor:
                cursor.execute("INSERT INTO parent VALUES('valid')")
            self.assertEqual(db.execute("SELECT id FROM parent"), [("valid",)])
        finally:
            db.close()

    def test_concurrent_reads_share_a_safe_read_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            db = DatabaseHandler("sqlite", {}, f"{directory}/orchestrator.db")
            try:
                db.execute("CREATE TABLE values_table (value INTEGER NOT NULL)")
                db.execute("INSERT INTO values_table VALUES (1)")
                errors = []

                def read_values():
                    try:
                        for _ in range(25):
                            self.assertEqual(
                                db.read_execute("SELECT value FROM values_table"),
                                [(1,)],
                            )
                    except Exception as error:
                        errors.append(error)

                threads = [threading.Thread(target=read_values) for _ in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                self.assertEqual(errors, [])
            finally:
                db.close()


class MetadataCleanupJobTest(unittest.TestCase):
    def test_cleanup_termination_does_not_mark_the_run_completed(self):
        store = MagicMock()
        should_terminate = MagicMock(return_value=False)

        with (
            patch("app.jobs.cleanup_orphans", return_value=False) as cleanup,
            self.assertRaises(JobTerminated),
        ):
            MetadataCleanupJob(store).run(
                "run-1", {"kind": "metadata_cleanup"}, should_terminate
            )

        cleanup.assert_called_once()
        self.assertIs(cleanup.call_args.kwargs["should_terminate"], should_terminate)
        self.assertNotIn(
            "completed",
            [call.kwargs.get("state") for call in store.update_run.call_args_list],
        )


class WholeJobProgressTest(unittest.TestCase):
    def test_scan_progress_retains_denominator_for_current_only_updates(self):
        progress = WholeJobProgress("reconcile")
        announced = progress.apply(
            {
                "state": "running",
                "progress_total": 618,
                "message": "Reconciling changed series roots (618 roots)",
            }
        )
        indexed = progress.apply(
            {"progress_current": 544, "message": "Indexing series 544/618"}
        )

        self.assertEqual(announced["progress_total"], PROGRESS_TOTAL)
        self.assertGreater(indexed["progress_current"], announced["progress_current"])
        self.assertEqual(indexed["progress_total"], PROGRESS_TOTAL)

    def test_progress_is_fixed_and_monotonic_across_stage_counter_resets(self):
        progress = WholeJobProgress("scan")
        first = progress.apply(
            {
                "state": "running",
                "progress_current": 1,
                "progress_total": 10,
                "message": "Indexed One",
            }
        )
        second = progress.apply(
            {
                "progress_current": 0,
                "progress_total": 50,
                "message": "Resolving new metadata",
            }
        )
        completed = progress.apply(
            {"state": "completed", "message": "Indexed 1 entries"}
        )

        self.assertEqual(first["progress_total"], PROGRESS_TOTAL)
        self.assertGreaterEqual(second["progress_current"], first["progress_current"])
        self.assertEqual(completed["progress_current"], PROGRESS_TOTAL)
        self.assertEqual(completed["progress_total"], PROGRESS_TOTAL)

    def test_terminal_failure_keeps_progress_partial(self):
        progress = WholeJobProgress("metadata_refresh")
        progress.apply(
            {
                "state": "running",
                "progress_current": 5,
                "progress_total": 10,
                "message": "Processing 5/10",
            }
        )
        failed = progress.apply(
            {
                "state": "failed",
                "progress_current": 5,
                "progress_total": 10,
                "message": "5 repair errors",
            }
        )

        self.assertLess(failed["progress_current"], PROGRESS_TOTAL)
        self.assertEqual(failed["progress_total"], PROGRESS_TOTAL)

    def test_completed_with_warnings_reaches_fixed_progress_total(self):
        progress = WholeJobProgress("intro_outro_detect")
        progress.apply(
            {
                "state": "running",
                "progress_current": 5,
                "progress_total": 10,
                "message": "Fingerprinting 5/10 episodes",
            }
        )
        completed = progress.apply(
            {
                "state": "completed_with_warnings",
                "progress_current": 9,
                "progress_total": 10,
                "message": "Detected 3 intro/outro markers; 1 failed",
            }
        )

        self.assertEqual(completed["progress_current"], PROGRESS_TOTAL)
        self.assertEqual(completed["progress_total"], PROGRESS_TOTAL)


class MetadataMissingInspectionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        self.db.execute(
            "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,entity_type TEXT)"
        )
        self.db.execute(
            "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,identifier_type TEXT,provider_id TEXT,is_primary INTEGER)"
        )
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT,PRIMARY KEY(entity_id,locale))"
        )
        self.db.execute(
            "CREATE TABLE metadata_missing_state("
            "provider TEXT NOT NULL,entity_type TEXT NOT NULL,provider_id TEXT NOT NULL,"
            "locale TEXT NOT NULL,state TEXT NOT NULL,attempts INTEGER NOT NULL,"
            "next_attempt_at TEXT,source_job_id TEXT,error TEXT,created_at TEXT NOT NULL,"
            "updated_at TEXT NOT NULL,PRIMARY KEY(provider,entity_type,provider_id,locale))"
        )
        self.db.execute(
            "CREATE TABLE enrichment_queue("
            "id TEXT PRIMARY KEY,entity_id TEXT,library_id TEXT,kind TEXT,locale TEXT,"
            "priority INTEGER,state TEXT,attempts INTEGER,next_attempt_at TEXT,"
            "lease_owner TEXT,lease_expires_at TEXT,source_job_id TEXT,error TEXT,"
            "created_at TEXT,updated_at TEXT,UNIQUE(entity_id,kind,locale))"
        )
        self.db.execute(
            "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,local_path TEXT)"
        )
        self.db.execute(
            "CREATE TABLE entity_person_credits(entity_id TEXT,provider TEXT,locale TEXT)"
        )
        self.db.execute(
            "CREATE TABLE people(provider TEXT,provider_person_id TEXT,image_url TEXT,local_path TEXT)"
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES('movie-1','library-1','movie')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('movie-1','tmdb','movie','42',1)"
        )

    def tearDown(self):
        self.db.close()
        self.directory.cleanup()

    def _ready_file(self, name: str) -> str:
        path = Path(self.directory.name) / name
        path.write_bytes(b"webp")
        return str(path)

    def test_credit_only_artist_search_keeps_local_identity_and_rejects_ambiguity(self):
        for column in (
            "parent_id",
            "relative_path",
            "match_method",
            "match_status",
            "match_confidence",
            "updated_at",
        ):
            self.db.execute(f"ALTER TABLE library_entities ADD COLUMN {column} TEXT")
        self.db.execute(
            "INSERT INTO library_entities(id,library_id,entity_type,relative_path) VALUES"
            "('guest','library-1','artist','Guest Artist'),"
            "('ambiguous','library-1','artist','Same Name'),"
            "('local-twin','library-1','artist','Twin'),"
            "('other-twin','library-1','artist','Twin')"
        )
        self.db.execute("CREATE TABLE music_artist_credits(track_id,artist_id)")
        self.db.execute(
            "INSERT INTO music_artist_credits VALUES('track','guest'),('track','ambiguous'),('track','local-twin')"
        )
        job = MetadataMissingJob(MagicMock(db=self.db))
        service = MagicMock()
        service.client.return_value.search.side_effect = [
            [{"title": "Guest Artist", "providerId": "mb-guest"}],
            [
                {"title": "Same Name", "providerId": "mb-1"},
                {"title": "Same Name", "providerId": "mb-2"},
            ],
        ]
        remaining, incomplete = job._recover_credit_only_artist_identities(
            [
                ("guest", "library-1", "Music", "artist", "Guest Artist", None),
                ("ambiguous", "library-1", "Music", "artist", "Same Name", None),
                ("local-twin", "library-1", "Music", "artist", "Twin", None),
            ],
            service,
            "run-1",
            lambda: False,
        )
        self.assertEqual(remaining, [])
        self.assertEqual([item["name"] for item in incomplete], ["Same Name", "Twin"])
        self.assertEqual(service.client.return_value.search.call_count, 2)
        self.assertEqual(
            self.db.execute(
                "SELECT entity_id,provider_id FROM entity_provider_ids WHERE provider='musicbrainz'"
            ),
            [("guest", "mb-guest")],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT provider_id,state FROM metadata_missing_state ORDER BY provider_id"
            ),
            [("ambiguous", "retry"), ("local-twin", "retry")],
        )

    def test_finds_partial_fields_and_each_missing_artwork_type(self):
        primary_path = self._ready_file("primary.webp")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie-1",
                "en",
                json.dumps(
                    {
                        "title": "Example",
                        "images": {"Primary": {"url": "/primary"}},
                    }
                ),
            ),
        )
        self.db.execute(
            "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?)",
            ("tmdb", "movie", "42", "", "Primary", "https://img/primary", primary_path),
        )
        document = {
            "title": "Example",
            "overview": "A complete overview",
            "images": [
                {"type": "Primary", "url": "https://img/unavailable-preferred"},
                {"type": "Primary", "url": "https://img/primary"},
                {"type": "Backdrop", "url": "https://img/backdrop"},
            ],
        }

        gaps, linked = _metadata_document_gaps(
            self.db, "tmdb", "movie", "42", "en", document
        )

        self.assertEqual(linked, [("movie-1", "library-1")])
        self.assertIn("metadata:overview", gaps)
        self.assertIn("artwork:Backdrop", gaps)
        self.assertIn("projection-artwork:Backdrop", gaps)
        self.assertNotIn("artwork:Primary", gaps)

    def test_accepts_selected_projection_identity_and_merged_trailer(self):
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie-1",
                "en",
                json.dumps(
                    {
                        "title": "Example",
                        "provider": "local",
                        "providerId": "local-movie-1",
                        "ids": [{"provider": "local", "id": "movie-1"}],
                        "trailers": [{"url": "https://youtube.com/watch?v=other"}],
                        "images": {},
                    }
                ),
            ),
        )
        gaps, _linked = _metadata_document_gaps(
            self.db,
            "tmdb",
            "movie",
            "42",
            "en",
            {
                "title": "Example",
                "provider": "tmdb",
                "providerId": "42",
                "ids": [{"provider": "tmdb", "id": "42"}],
                "trailers": [{"url": "https://youtube.com/watch?v=source"}],
                "images": [],
            },
        )

        self.assertFalse(
            {
                "metadata:provider",
                "metadata:providerId",
                "metadata:ids",
                "metadata:trailers",
            }
            & gaps
        )

    def test_detects_missing_provider_title_for_a_season(self):
        self.db.execute(
            "INSERT INTO library_entities VALUES('season-1','library-1','season')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('season-1','tvdb','season','1726050',1)"
        )
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            ("season-1", "en", json.dumps({"title": "Season 1", "images": {}})),
        )

        gaps, _linked = _metadata_document_gaps(
            self.db,
            "tvdb",
            "season",
            "1726050",
            "en",
            {"title": None, "seasonNumber": 1, "images": [], "children": []},
        )

        self.assertIn("metadata:title", gaps)

    def test_detects_projection_missing_a_cached_artwork_blurhash(self):
        self.db.execute("ALTER TABLE metadata_images ADD COLUMN blur_hash TEXT")
        primary_path = self._ready_file("primary-hash.webp")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie-1",
                "en",
                json.dumps(
                    {
                        "title": "Example",
                        "images": {"Primary": {"url": "/primary"}},
                    }
                ),
            ),
        )
        self.db.execute(
            "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?)",
            (
                "tmdb",
                "movie",
                "42",
                "",
                "Primary",
                "https://img/primary",
                primary_path,
                "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
            ),
        )
        gaps, _linked = _metadata_document_gaps(
            self.db,
            "tmdb",
            "movie",
            "42",
            "en",
            {
                "title": "Example",
                "images": [{"type": "Primary", "url": "https://img/primary"}],
            },
        )
        self.assertIn("projection-artwork-blurhash:Primary", gaps)

    def test_detects_missing_credits_and_portraits(self):
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            ("movie-1", "en", json.dumps({"title": "Example"})),
        )
        document = {
            "title": "Example",
            "images": [],
            "credits": {
                "cast": [
                    {
                        "id": "person-1",
                        "name": "Actor",
                        "imageUrl": "https://img/person",
                    }
                ],
                "crew": [],
            },
        }

        gaps, _linked = _metadata_document_gaps(
            self.db, "tmdb", "movie", "42", "en", document
        )

        self.assertIn("credits", gaps)
        self.assertIn("portrait", gaps)

    def test_job_synchronously_repairs_and_publishes_partial_cached_document(self):
        primary_path = self._ready_file("job-primary.webp")
        backdrop_path = str(Path(self.directory.name) / "job-backdrop.webp")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie-1",
                "en",
                json.dumps(
                    {
                        "title": "Example",
                        "images": {"Primary": {"url": "/primary"}},
                    }
                ),
            ),
        )
        self.db.execute(
            "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?)",
            ("tmdb", "movie", "42", "", "Primary", "https://img/primary", primary_path),
        )
        document = {
            "title": "Example",
            "overview": "A complete overview",
            "images": [
                {"type": "Primary", "url": "https://img/primary"},
                {"type": "Backdrop", "url": "https://img/backdrop"},
            ],
        }

        class Cache:
            @staticmethod
            def get(*_args):
                return dict(document)

        class Ingest:
            metadata_service = type("MetadataService", (), {"cache": Cache()})()

            @staticmethod
            def locales():
                return ["en"]

            @staticmethod
            def ingest_document(*_args):
                Path(backdrop_path).write_bytes(b"webp")
                self_db.execute(
                    "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?)",
                    (
                        "tmdb",
                        "movie",
                        "42",
                        "",
                        "Backdrop",
                        "https://img/backdrop",
                        backdrop_path,
                    ),
                )
                self_db.execute(
                    "UPDATE catalog_item_projection SET payload=? WHERE entity_id='movie-1' AND locale='en'",
                    (
                        json.dumps(
                            {
                                "title": "Example",
                                "overview": "A complete overview",
                                "images": {
                                    "Primary": {"url": "/primary"},
                                    "Backdrop": {"url": "/backdrop"},
                                },
                            }
                        ),
                    ),
                )

        self_db = self.db
        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()
        read_model = MagicMock()

        with (
            patch("app.jobs.MetadataIngestService", return_value=ingest) as factory,
            patch("app.catalog_read_model.CatalogReadModel", return_value=read_model),
        ):
            MetadataMissingJob(store).run("run-1", {"config": {"batchSize": 1}})

        factory.assert_called_once_with(background_assets=False)
        read_model.refresh_roots.assert_called_once_with(["movie-1"])
        self.assertEqual(
            store.updates[0]["message"], "Discovering metadata work · 0/1 documents"
        )
        self.assertEqual(
            store.updates[-2]["message"],
            "Refreshing metadata · movie tmdb:42 · 1/1 documents",
        )
        self.assertEqual(store.updates[-1]["state"], "completed")
        self.assertIn("repaired 1", store.updates[-1]["message"])

    def test_providerless_entities_queue_a_forced_targeted_recovery_reconcile(self):
        self.db.execute(
            "CREATE TABLE libraries(id TEXT PRIMARY KEY,name TEXT,type TEXT)"
        )
        self.db.execute("INSERT INTO libraries VALUES('library-1','Music','music')")
        self.db.execute("ALTER TABLE library_entities ADD COLUMN relative_path TEXT")
        self.db.execute(
            "INSERT INTO library_entities VALUES('release-1','library-1','release','Artist/Album')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('release-1','lastfm','release','artist-album',0)"
        )

        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()
        coordinator = CatalogWorkCoordinator()
        coordinator.acquire_metadata()
        runtime = MagicMock()
        runtime.thread = None
        runtime.enqueue.return_value = {"id": "scan-1", "state": "queued"}
        runtime.wait_for_job.return_value = {"id": "scan-1", "state": "completed"}

        def enqueue(*args, **kwargs):
            self.assertTrue(coordinator.can_start_inventory())
            return {"id": "scan-1", "state": "queued"}

        runtime.enqueue.side_effect = enqueue

        try:
            failures, incomplete = MetadataMissingJob(
                store,
                runtime,
                catalog_work_coordinator=coordinator,
            )._recover_missing_primary_entities("run-1", lambda: False)
        finally:
            coordinator.release_metadata()

        self.assertEqual(failures, [])
        self.assertEqual(incomplete[0]["libraryId"], "library-1")
        runtime.start.assert_called_once_with()
        runtime.enqueue.assert_called_once_with(
            "library-1",
            "reconcile",
            targets={"Artist"},
            force_metadata=True,
        )
        runtime.wait_for_job.assert_called_once_with(
            "scan-1", should_terminate=unittest.mock.ANY
        )

    def test_job_does_not_refetch_complete_stale_cache_document(self):
        document = {"title": "Example", "images": [], "_stale": True}
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            ("movie-1", "en", json.dumps({"title": "Example", "images": {}})),
        )
        ingest = MagicMock()
        ingest.locales.return_value = ["en"]
        ingest.metadata_service.cache.get.return_value = document
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=ingest):
            MetadataMissingJob(store).run("run-1", {"config": {"batchSize": 1}})

        ingest.ingest_locales.assert_not_called()
        ingest.ingest_document.assert_not_called()
        self.assertEqual(store.updates[-1]["state"], "completed")
        self.assertIn("repaired 0", store.updates[-1]["message"])

    def test_successful_document_is_not_reprocessed_on_the_next_run(self):
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            ("movie-1", "en", json.dumps({"title": "Example", "images": {}})),
        )

        class Cache:
            @staticmethod
            def get(*_args):
                return {"title": "Example", "images": []}

        class Ingest:
            metadata_service = type(
                "MetadataService", (), {"cache": Cache(), "credentials": {}}
            )()

            @staticmethod
            def locales():
                return ["en"]

            @staticmethod
            def ingest_document(*_args, **_kwargs):
                raise AssertionError("a completed document was reprocessed")

        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=Ingest()):
            job = MetadataMissingJob(store)
            job.run("run-1", {"config": {"batchSize": 1}})
            job.run("run-2", {"config": {"batchSize": 1}})

        self.assertEqual(
            self.db.execute(
                "SELECT state,attempts FROM metadata_missing_state "
                "WHERE provider='tmdb' AND entity_type='movie' AND provider_id='42' "
                "AND locale='en'"
            ),
            [("completed", 0)],
        )
        self.assertIn("Checked 0 metadata documents", store.updates[-1]["message"])

    def test_permanent_provider_failure_is_not_retried(self):
        class Cache:
            @staticmethod
            def get(*_args):
                return None

        class Ingest:
            metadata_service = type(
                "MetadataService", (), {"cache": Cache(), "credentials": {}}
            )()

            def __init__(self):
                self.calls = 0

            @staticmethod
            def locales():
                return ["en"]

            def ingest_locales(self, *_args, **_kwargs):
                self.calls += 1
                raise ProviderNotFoundError("identity is gone")

        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=ingest):
            job = MetadataMissingJob(store)
            job.run("run-1", {"config": {"batchSize": 1}})
            job.run("run-2", {"config": {"batchSize": 1}})

        self.assertEqual(ingest.calls, 1)
        self.assertEqual(
            self.db.execute(
                "SELECT state,attempts,next_attempt_at FROM metadata_missing_state "
                "WHERE provider='tmdb' AND entity_type='movie' AND provider_id='42' "
                "AND locale='en'"
            ),
            [("failed", 1, None)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT state,attempts,next_attempt_at FROM enrichment_queue"
            ),
            [("failed", 1, None)],
        )

    def test_transient_failure_resumes_after_due_time_from_a_new_job(self):
        document = {"title": "Recovered", "images": []}

        class Cache:
            @staticmethod
            def get(*_args):
                return None

        class Ingest:
            metadata_service = type(
                "MetadataService", (), {"cache": Cache(), "credentials": {}}
            )()

            def __init__(self):
                self.calls = 0

            @staticmethod
            def locales():
                return ["en"]

            def ingest_locales(self, *_args, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise ProviderError("temporary outage")
                self_db.execute(
                    "UPDATE catalog_item_projection SET payload=? "
                    "WHERE entity_id='movie-1' AND locale='en'",
                    (json.dumps(document),),
                )
                return {"en": document}

        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            ("movie-1", "en", json.dumps({"images": {}})),
        )
        self_db = self.db
        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=ingest):
            job = MetadataMissingJob(store)
            job.run("run-1", {"config": {"batchSize": 1}})
            job.run("run-2", {"config": {"batchSize": 1}})
            self.assertEqual(ingest.calls, 1)
            self.db.execute(
                "UPDATE metadata_missing_state SET next_attempt_at='1970-01-01T00:00:00+00:00'"
            )
            self.db.execute(
                "UPDATE enrichment_queue SET next_attempt_at='1970-01-01T00:00:00+00:00'"
            )
            MetadataMissingJob(store).run("run-3", {"config": {"batchSize": 1}})

        self.assertEqual(ingest.calls, 2)
        self.assertEqual(
            self.db.execute(
                "SELECT state,attempts,next_attempt_at FROM metadata_missing_state"
            ),
            [("completed", 1, None)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT state,attempts,next_attempt_at FROM enrichment_queue"
            ),
            [("completed", 1, None)],
        )

    def test_musicbrainz_repair_uses_one_neutral_provider_locale(self):
        self.db.execute("DELETE FROM entity_provider_ids WHERE entity_id='movie-1'")
        self.db.execute("DELETE FROM library_entities WHERE id='movie-1'")
        self.db.execute(
            "INSERT INTO library_entities VALUES('track-1','library-1','track')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('track-1','musicbrainz','recording','recording-1',1)"
        )
        for locale in ("en", "ja"):
            self.db.execute(
                "INSERT INTO catalog_item_projection VALUES(?,?,?)",
                ("track-1", locale, json.dumps({"title": "Track", "images": {}})),
            )

        class Cache:
            @staticmethod
            def get(provider, entity_type, provider_id, locale):
                if (
                    provider,
                    entity_type,
                    provider_id,
                    locale,
                ) == ("musicbrainz", "track", "recording-1", ""):
                    return {"title": "Track", "images": []}
                return None

        class Ingest:
            metadata_service = type("MetadataService", (), {"cache": Cache()})()

            @staticmethod
            def locales():
                return ["en", "ja"]

            def __init__(self):
                self.materialized = []
                self.fetches = []

            def ingest_document(
                self, provider, entity_type, provider_id, locale, document, **_kwargs
            ):
                self.materialized.append(
                    (provider, entity_type, provider_id, locale, document)
                )

            def ingest_locales(
                self, provider, entity_type, provider_id, locales, **_kwargs
            ):
                self.fetches.append((provider, entity_type, provider_id, list(locales)))
                return {}

        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with (
            patch("app.jobs.MetadataIngestService", return_value=ingest),
            patch("app.catalog_read_model.CatalogReadModel"),
        ):
            MetadataMissingJob(store).run("run-1", {"config": {"batchSize": 1}})

        self.assertEqual(ingest.fetches, [])
        self.assertEqual(
            [value[:4] for value in ingest.materialized],
            [("musicbrainz", "track", "recording-1", "")],
        )

    def test_job_refetches_a_cached_season_without_a_provider_title(self):
        self.db.execute(
            "INSERT INTO library_entities VALUES('season-1','library-1','season')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('season-1','tvdb','season','1726050',1)"
        )
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            ("season-1", "en", json.dumps({"title": "Season 1", "images": {}})),
        )
        cached = {"title": None, "seasonNumber": 1, "images": [], "children": []}
        fetched = {
            "title": "邂逅 (Kaikō / Kaikou)",
            "seasonNumber": 1,
            "images": [],
            "children": [],
        }

        class Cache:
            @staticmethod
            def get(_provider, entity_type, _provider_id, _locale):
                return (
                    cached
                    if entity_type == "season"
                    else {
                        "title": "Example",
                        "images": [],
                    }
                )

        class Ingest:
            metadata_service = type("MetadataService", (), {"cache": Cache()})()

            def __init__(self):
                self.fetches = []

            @staticmethod
            def locales():
                return ["en"]

            def ingest_locales(
                self, provider, entity_type, provider_id, locales, **_kwargs
            ):
                self.fetches.append((provider, entity_type, provider_id, locales))
                return {"en": fetched}

            @staticmethod
            def ingest_document(*_args, **_kwargs):
                return None

        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=ingest):
            MetadataMissingJob(store).run("run-1", {"config": {"batchSize": 1}})

        self.assertEqual(ingest.fetches, [("tvdb", "season", "1726050", ["en"])])

    def test_job_completes_when_metadata_is_legitimately_unavailable(self):
        class Cache:
            @staticmethod
            def get(*_args):
                return None

        class Ingest:
            metadata_service = type("MetadataService", (), {"cache": Cache()})()

            @staticmethod
            def locales():
                return ["en"]

            @staticmethod
            def ingest_locales(*_args, **_kwargs):
                return {}

        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=Ingest()):
            MetadataMissingJob(store).run("run-1", {"config": {"batchSize": 1}})

        final_update = store.updates[-1]
        self.assertEqual(final_update["state"], "completed")
        self.assertIsNone(final_update.get("error"))
        self.assertIn("1 repairs remain incomplete", final_update["message"])

    def test_job_fails_when_provider_repair_raises_an_error(self):
        class Cache:
            @staticmethod
            def get(*_args):
                return None

        class Ingest:
            metadata_service = type("MetadataService", (), {"cache": Cache()})()

            @staticmethod
            def locales():
                return ["en"]

            @staticmethod
            def ingest_locales(*_args, **_kwargs):
                raise ValueError("provider response was invalid")

        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=Ingest()):
            MetadataMissingJob(store).run("run-1", {"config": {"batchSize": 1}})

        final_update = store.updates[-1]
        self.assertEqual(final_update["state"], "failed")
        self.assertIn("1 repair errors", final_update["error"])

    def test_forced_refresh_passes_asset_preservation_through_to_ingest(self):
        class Cache:
            @staticmethod
            def get(*_args):
                return None

        class Ingest:
            metadata_service = type("MetadataService", (), {"cache": Cache()})()

            def __init__(self):
                self.kwargs = None

            @staticmethod
            def locales():
                return ["en"]

            def ingest_locales(self, *_args, **kwargs):
                self.kwargs = kwargs
                return {"en": {"title": "Example", "images": []}}

        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=ingest):
            MetadataMissingJob(store).run(
                "run-1",
                {"config": {"batchSize": 1}},
                force=True,
                force_assets=False,
            )

        self.assertEqual(ingest.kwargs, {"force": True, "force_assets": False})

    def test_upgrade_refetches_without_projecting_unchanged_documents(self):
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie-1",
                "en",
                json.dumps(
                    {"title": "Example", "overview": "Old overview", "images": {}}
                ),
            ),
        )
        previous = {"title": "Example", "overview": "Old overview", "images": []}
        fresh = {"title": "Example", "overview": "New overview", "images": []}

        class Cache:
            @staticmethod
            def get(*_args):
                return dict(previous)

        class Service:
            def __init__(self):
                self.cache = Cache()
                self.fetches = []

            def fetch_locales(self, *args, **kwargs):
                self.fetches.append((args, kwargs))
                return {"en": dict(fresh)}

        class Ingest:
            def __init__(self):
                self.metadata_service = Service()
                self.materialized = []

            @staticmethod
            def locales():
                return ["en"]

            def ingest_document(
                self, provider, entity_type, provider_id, locale, document, **kwargs
            ):
                self.materialized.append(
                    (provider, entity_type, provider_id, locale, kwargs)
                )
                self_db.execute(
                    "UPDATE catalog_item_projection SET payload=? WHERE entity_id='movie-1' AND locale='en'",
                    (
                        json.dumps(
                            {
                                "title": "Example",
                                "overview": document["overview"],
                                "images": {},
                            }
                        ),
                    ),
                )

        self_db = self.db
        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()
        read_model = MagicMock()

        with (
            patch("app.jobs.MetadataIngestService", return_value=ingest),
            patch("app.catalog_read_model.CatalogReadModel", return_value=read_model),
        ):
            MetadataUpgradeJob(store).run("run-1", {"config": {"batchSize": 1}})

        self.assertEqual(
            ingest.metadata_service.fetches[0][1],
            {"force": True, "project": False, "batch_cache_writes": True},
        )
        self.assertEqual(
            ingest.materialized[0][-1],
            {"force_assets": False, "reproject_assets": False},
        )
        self.assertIn("upgraded 1", store.updates[-1]["message"])
        self.assertEqual(json.loads(store.updates[-1]["error_details"])["upgraded"], 1)
        read_model.refresh_roots.assert_called_once_with(["movie-1"])

    def test_upgrade_skips_cached_document_with_completed_digest(self):
        self.db.execute(
            "CREATE TABLE metadata_upgrade_state("
            "provider TEXT NOT NULL,entity_type TEXT NOT NULL,provider_id TEXT NOT NULL,"
            "locale TEXT NOT NULL,upgrade_version INTEGER NOT NULL,"
            "document_digest TEXT NOT NULL,completed_at TEXT NOT NULL,"
            "PRIMARY KEY(provider,entity_type,provider_id,locale))"
        )
        document = {"title": "Example", "overview": "Current", "images": []}
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            ("movie-1", "en", json.dumps(document)),
        )
        self.db.execute(
            "INSERT INTO metadata_upgrade_state VALUES(?,?,?,?,?,?,?)",
            (
                "tmdb",
                "movie",
                "42",
                "en",
                METADATA_UPGRADE_VERSION,
                _metadata_upgrade_digest(document),
                "completed",
            ),
        )

        class Cache:
            @staticmethod
            def get(*_args):
                return dict(document)

        class Service:
            credentials = {}

            def __init__(self):
                self.cache = Cache()
                self.fetches = []

            def fetch_locales(self, *args, **kwargs):
                self.fetches.append((args, kwargs))
                raise AssertionError("a completed upgrade must not refetch")

        class Ingest:
            def __init__(self):
                self.metadata_service = Service()
                self.materialized = []

            @staticmethod
            def locales():
                return ["en"]

            def ingest_document(self, *args, **kwargs):
                self.materialized.append((args, kwargs))
                raise AssertionError("a complete upgrade must not materialize")

        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()

        with patch("app.jobs.MetadataIngestService", return_value=ingest):
            MetadataUpgradeJob(store).run("run-1", {"config": {"batchSize": 1}})

        self.assertEqual(ingest.metadata_service.fetches, [])
        self.assertEqual(ingest.materialized, [])
        stats = json.loads(store.updates[-1]["scan_stats"])
        self.assertEqual(stats["totalDocuments"], 1)
        self.assertEqual(stats["skippedDocuments"], 1)
        self.assertEqual(stats["providerRequests"], 0)
        self.assertEqual(stats["projectionCalls"], 0)
        self.assertEqual(stats["unchangedDocuments"], 1)

    def test_upgrade_batches_root_refreshes_for_changed_documents(self):
        self.db.execute(
            "INSERT INTO library_entities VALUES('movie-2','library-1','movie')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('movie-2','tmdb','movie','43',1)"
        )
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie-2",
                "en",
                json.dumps(
                    {"title": "Second", "overview": "Old overview", "images": {}}
                ),
            ),
        )
        previous = {
            "42": {"title": "Example", "overview": "Old overview", "images": []},
            "43": {"title": "Second", "overview": "Old overview", "images": []},
        }
        fresh = {
            "42": {"title": "Example", "overview": "New overview", "images": []},
            "43": {"title": "Second", "overview": "New overview", "images": []},
        }

        class Cache:
            @staticmethod
            def get(_provider, _entity_type, provider_id, _locale):
                return dict(previous[provider_id])

        class Service:
            credentials = {}

            def __init__(self):
                self.cache = Cache()
                self.fetches = []

            def fetch_locales(self, *args, **kwargs):
                self.fetches.append((args, kwargs))
                return {args[3][0]: dict(fresh[args[2]])}

        class Ingest:
            def __init__(self):
                self.metadata_service = Service()
                self.materialized = []

            @staticmethod
            def locales():
                return ["en"]

            def ingest_document(
                self, provider, entity_type, provider_id, locale, document, **kwargs
            ):
                self.materialized.append(
                    (provider, entity_type, provider_id, locale, kwargs)
                )
                entity_id = {"42": "movie-1", "43": "movie-2"}[provider_id]
                self_db.execute(
                    "UPDATE catalog_item_projection SET payload=? WHERE entity_id=? AND locale=?",
                    (json.dumps(document), entity_id, locale),
                )

        self_db = self.db
        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()
        read_model = MagicMock()

        with (
            patch("app.jobs.MetadataIngestService", return_value=ingest),
            patch("app.catalog_read_model.CatalogReadModel", return_value=read_model),
        ):
            MetadataUpgradeJob(store).run("run-1", {"config": {"batchSize": 2}})

        self.assertEqual(len(ingest.metadata_service.fetches), 2)
        self.assertEqual(len(ingest.materialized), 2)
        self.assertTrue(
            all(
                values[-1] == {"force_assets": False, "reproject_assets": False}
                for values in ingest.materialized
            )
        )
        read_model.refresh_roots.assert_called_once_with(["movie-1", "movie-2"])
        stats = json.loads(store.updates[-1]["scan_stats"])
        self.assertEqual(stats["changedDocuments"], 2)
        self.assertEqual(stats["projectionCalls"], 2)
        self.assertEqual(stats["rootRefreshCalls"], 1)
        self.assertEqual(stats["rootRefreshRoots"], 2)
        self.assertGreater(stats["writerOperations"], 0)

    def test_upgrade_keeps_completions_retryable_when_root_refresh_fails(self):
        self.db.execute(
            "CREATE TABLE metadata_upgrade_state("
            "provider TEXT NOT NULL,entity_type TEXT NOT NULL,provider_id TEXT NOT NULL,"
            "locale TEXT NOT NULL,upgrade_version INTEGER NOT NULL,"
            "document_digest TEXT NOT NULL,completed_at TEXT NOT NULL,"
            "PRIMARY KEY(provider,entity_type,provider_id,locale))"
        )
        previous = {"title": "Example", "overview": "Old", "images": []}
        fresh = {"title": "Example", "overview": "New", "images": []}

        class Cache:
            @staticmethod
            def get(*_args):
                return dict(previous)

        class Service:
            credentials = {}

            def __init__(self):
                self.cache = Cache()

            @staticmethod
            def fetch_locales(*_args, **_kwargs):
                return {"en": dict(fresh)}

        class Ingest:
            def __init__(self):
                self.metadata_service = Service()

            @staticmethod
            def locales():
                return ["en"]

            ingest_document = MagicMock()

        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()
        read_model = MagicMock()
        read_model.refresh_roots.side_effect = RuntimeError("projection unavailable")

        with (
            patch("app.jobs.MetadataIngestService", return_value=ingest),
            patch("app.catalog_read_model.CatalogReadModel", return_value=read_model),
        ):
            MetadataUpgradeJob(store).run("run-1", {"config": {"batchSize": 1}})

        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM metadata_upgrade_state")[0][0], 0
        )
        stats = json.loads(store.updates[-1]["scan_stats"])
        self.assertEqual(stats["completionWrites"], 0)
        self.assertEqual(stats["stateWrites"], 0)

    def test_upgrade_counts_neutral_music_document_once(self):
        self.db.execute("DELETE FROM entity_provider_ids")
        self.db.execute("DELETE FROM library_entities")
        self.db.execute(
            "INSERT INTO library_entities VALUES('track-1','library-1','track')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('track-1','musicbrainz','recording','recording-1',1)"
        )
        for locale in ("en", "ja", "zh-TW"):
            self.db.execute(
                "INSERT INTO catalog_item_projection VALUES(?,?,?)",
                (
                    "track-1",
                    locale,
                    json.dumps(
                        {
                            "title": "Old track",
                            "overview": "Old overview",
                            "images": {},
                        }
                    ),
                ),
            )
        previous = {"title": "Old track", "overview": "Old overview", "images": []}
        fresh = {"title": "New track", "overview": "New overview", "images": []}

        class Cache:
            @staticmethod
            def get(*_args):
                return dict(previous)

        class Service:
            credentials = {}

            def __init__(self):
                self.cache = Cache()
                self.fetches = []

            def fetch_locales(self, *args, **kwargs):
                self.fetches.append((args, kwargs))
                return {"": dict(fresh)}

        class Ingest:
            def __init__(self):
                self.metadata_service = Service()
                self.materialized = []

            @staticmethod
            def locales():
                return ["en", "ja", "zh-TW"]

            def ingest_document(
                self, provider, entity_type, provider_id, locale, document, **kwargs
            ):
                self.materialized.append(
                    (provider, entity_type, provider_id, locale, kwargs)
                )
                for display_locale in self.locales():
                    self_db.execute(
                        "UPDATE catalog_item_projection SET payload=? WHERE entity_id=? AND locale=?",
                        (json.dumps(document), "track-1", display_locale),
                    )

        self_db = self.db
        ingest = Ingest()
        store = type(
            "Store",
            (),
            {
                "db": self.db,
                "updates": [],
                "update_run": lambda value, _run_id, **fields: value.updates.append(
                    fields
                ),
            },
        )()
        read_model = MagicMock()

        with (
            patch("app.jobs.MetadataIngestService", return_value=ingest),
            patch("app.catalog_read_model.CatalogReadModel", return_value=read_model),
        ):
            MetadataUpgradeJob(store).run("run-1", {"config": {"batchSize": 1}})

        self.assertEqual(len(ingest.metadata_service.fetches), 1)
        self.assertEqual(ingest.metadata_service.fetches[0][0][3], [""])
        self.assertEqual(len(ingest.materialized), 1)
        self.assertEqual(store.updates[0]["progress_total"], 1)
        stats = json.loads(store.updates[-1]["scan_stats"])
        self.assertEqual(stats["totalDocuments"], 1)
        self.assertEqual(stats["changedDocuments"], 1)
        self.assertEqual(stats["providerRequests"], 1)
        self.assertEqual(stats["materializedDocuments"], 1)
        self.assertEqual(stats["projectionCalls"], 3)


class MissingTvChildIdentityRepairTest(unittest.TestCase):
    def setUp(self):
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        self.db.execute(
            "CREATE TABLE library_entities("
            "id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT,"
            "season_number INTEGER,episode_number INTEGER,match_status TEXT,"
            "match_confidence REAL,match_method TEXT,updated_at TEXT)"
        )
        self.db.execute(
            "CREATE TABLE entity_provider_ids("
            "entity_id TEXT,provider TEXT,identifier_type TEXT,provider_id TEXT,"
            "is_primary INTEGER,PRIMARY KEY(entity_id,provider,identifier_type))"
        )
        self.db.execute(
            "CREATE TABLE metadata_missing_state("
            "provider TEXT NOT NULL,entity_type TEXT NOT NULL,provider_id TEXT NOT NULL,"
            "locale TEXT NOT NULL,state TEXT NOT NULL,attempts INTEGER NOT NULL,"
            "next_attempt_at TEXT,source_job_id TEXT,error TEXT,created_at TEXT NOT NULL,"
            "updated_at TEXT NOT NULL,PRIMARY KEY(provider,entity_type,provider_id,locale))"
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES"
            "('series-1','library-1',NULL,'series',NULL,NULL,'matched',1.0,'scan', 'now'),"
            "('season-1','library-1','series-1','season',1,NULL,'unresolved',NULL,NULL,'now'),"
            "('episode-1','library-1','season-1','episode',1,1,'unresolved',NULL,NULL,'now'),"
            "('episode-2','library-1','season-1','episode',1,2,'unresolved',NULL,NULL,'now')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES"
            "('series-1','tvdb','series','458309',1)"
        )

    def tearDown(self):
        self.db.close()

    def test_reconstructs_missing_season_and_episode_ids_from_tvdb_series(self):
        class Service:
            def __init__(self):
                self.calls = []

            def series_child_ids(self, provider, provider_id):
                self.calls.append((provider, provider_id))
                return {
                    "seasons": [{"seasonNumber": 1, "providerId": "season-1"}],
                    "episodes": [
                        {
                            "seasonNumber": 1,
                            "episodeNumber": 1,
                            "providerId": "episode-1",
                        },
                        {
                            "seasonNumber": 1,
                            "episodeNumber": 2,
                            "providerId": "episode-2",
                        },
                    ],
                }

        service = Service()

        repaired = _repair_missing_tv_child_identities(self.db, service)

        self.assertEqual(repaired, 3)
        self.assertEqual(service.calls, [("tvdb", "458309")])
        self.assertEqual(
            self.db.execute(
                "SELECT entity_id,identifier_type,provider_id,is_primary "
                "FROM entity_provider_ids WHERE entity_id<>'series-1' "
                "ORDER BY identifier_type,entity_id"
            ),
            [
                ("episode-1", "episode", "episode-1", 1),
                ("episode-2", "episode", "episode-2", 1),
                ("season-1", "season", "season-1", 1),
            ],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT id,match_status,match_method FROM library_entities "
                "WHERE id<>'series-1' ORDER BY id"
            ),
            [
                ("episode-1", "matched", "parent_resolution"),
                ("episode-2", "matched", "parent_resolution"),
                ("season-1", "matched", "parent_resolution"),
            ],
        )

    def test_permanently_missing_tvdb_hierarchy_is_attempted_once(self):
        class Service:
            def __init__(self):
                self.calls = 0

            def series_child_ids(self, provider, provider_id):
                self.calls += 1
                raise ProviderNotFoundError("series is gone")

        service = Service()

        self.assertEqual(
            _repair_missing_tv_child_identities(self.db, service, run_id="run-1"),
            0,
        )
        self.assertEqual(
            _repair_missing_tv_child_identities(self.db, service, run_id="run-2"),
            0,
        )
        self.assertEqual(service.calls, 1)
        self.assertEqual(
            self.db.execute(
                "SELECT state,attempts,next_attempt_at FROM metadata_missing_state"
            ),
            [("failed", 1, None)],
        )


class JobMappingTest(unittest.TestCase):
    @staticmethod
    def _scheduler_store():
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE job_definitions (id TEXT PRIMARY KEY, job_key TEXT UNIQUE NOT NULL, name TEXT NOT NULL, description TEXT, kind TEXT NOT NULL, interval_minutes INTEGER NOT NULL DEFAULT 1440, enabled INTEGER NOT NULL DEFAULT 1, config TEXT NOT NULL DEFAULT '{}', next_run_at TEXT, last_run_at TEXT, last_run_id TEXT, last_state TEXT NOT NULL DEFAULT 'idle', last_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE job_runs (id TEXT PRIMARY KEY, definition_id TEXT NOT NULL, library_id TEXT, kind TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued', progress_current INTEGER NOT NULL DEFAULT 0, progress_total INTEGER NOT NULL DEFAULT 0, message TEXT, error TEXT, error_details TEXT, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, thread_name TEXT)"
        )
        db.execute(
            "CREATE TABLE job_schedule_triggers (id TEXT PRIMARY KEY, definition_id TEXT NOT NULL, trigger_type TEXT NOT NULL, interval_seconds INTEGER, time_of_day TEXT, weekday INTEGER, next_run_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        store = JobStore.__new__(JobStore)
        store.db = db
        return db, store

    def test_definition_mapping_uses_all_persisted_columns(self):
        row = (
            "id",
            "key",
            "Name",
            "Description",
            "kind",
            60,
            1,
            '{"libraryId":"library-1"}',
            "next",
            "last",
            "run",
            "completed",
            "done",
            "created",
            "updated",
        )
        value = JobStore._definition(row)
        self.assertEqual(value["config"], {"libraryId": "library-1"})
        self.assertEqual(value["nextRunAt"], "next")
        self.assertEqual(value["lastRunAt"], "last")
        self.assertEqual(value["lastRunId"], "run")
        self.assertEqual(value["lastState"], "completed")
        self.assertEqual(value["lastMessage"], "done")
        self.assertEqual(value["createdAt"], "created")
        self.assertEqual(value["updatedAt"], "updated")
        self.assertTrue(value["enabled"])

    def test_run_mapping_preserves_progress_and_thread(self):
        row = (
            "run",
            "definition",
            None,
            "metadata_refresh",
            "running",
            4,
            10,
            "Working",
            None,
            None,
            "created",
            "started",
            None,
            "worker",
        )
        value = JobStore._run(row)
        self.assertEqual(value["progressCurrent"], 4)
        self.assertEqual(value["threadName"], "worker")

    def test_run_mapping_accepts_structured_progress_detail(self):
        row = (
            "run",
            "definition",
            None,
            "trickplay_extract",
            "running",
            1200,
            10000,
            "Extracting trickplay",
            None,
            None,
            "created",
            "started",
            None,
            "worker",
            "extraction",
            "Extracting trickplay",
            12,
            87,
            "videos",
            "Dune.mkv",
            None,
            "{}",
        )
        value = JobStore._run(row)
        self.assertEqual(
            value["progressDetail"],
            {
                "phase": "extraction",
                "label": "Extracting trickplay",
                "current": 12,
                "total": 87,
                "unit": "videos",
                "item": "Dune.mkv",
            },
        )

    def test_run_mapping_accepts_music_scan_stats_after_progress_detail(self):
        row = (
            "run",
            "definition",
            "library-1",
            "library_scan",
            "completed",
            10000,
            10000,
            "Completed",
            None,
            None,
            "created",
            "started",
            "finished",
            "worker",
            "discovery",
            "Indexing discovered music albums",
            4,
            4,
            "albums",
            "4",
            '{"tagParses":4,"contentFingerprintBytes":0}',
            "trigger-1",
            '{"refreshAll":false}',
        )

        value = JobStore._run(row)

        self.assertEqual(
            value["scanStats"],
            {"tagParses": 4, "contentFingerprintBytes": 0},
        )
        self.assertEqual(value["sourceTriggerId"], "trigger-1")
        self.assertEqual(value["options"], {"refreshAll": False})

    def test_default_tasks_include_orphan_cleanup(self):
        db, store = self._scheduler_store()
        try:
            store.ensure_defaults()

            cleanup = store.by_key("metadata_cleanup")
            self.assertIsNotNone(cleanup)
            self.assertEqual(cleanup["kind"], "metadata_cleanup")
            self.assertEqual(cleanup["intervalMinutes"], 10080)
        finally:
            db.close()

    def test_completed_old_music_repair_queues_one_credit_backfill(self):
        db, store = self._scheduler_store()
        self.addCleanup(db.close)
        old = store.ensure(
            "music_catalog_repair",
            "Repair music catalog identities",
            "",
            "music_catalog_repair",
            config={"repairVersion": 1},
            enabled=False,
        )
        db.execute(
            "UPDATE job_definitions SET last_run_at='2026-01-01',last_state='completed' WHERE id=?",
            (old["id"],),
        )
        store.ensure_defaults()
        self.assertEqual(
            store.by_key("music_catalog_repair")["config"],
            {"repairVersion": 2, "repairInventory": False},
        )

        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.store = store
        with patch.object(store, "due_triggers", return_value=[]):
            scheduler._schedule_due()
            scheduler._schedule_due()
            runs = store.runs(old["id"])
            self.assertEqual([run["state"] for run in runs], ["queued"])
            self.assertIsNone(store.by_key("music_catalog_repair")["nextRunAt"])
            store.update_run(runs[0]["id"], state="completed")
            store.ensure_defaults()
            scheduler._schedule_due()
            self.assertEqual(len(store.runs(old["id"])), 1)

    def test_default_metadata_refresh_is_available_without_a_schedule(self):
        db, store = self._scheduler_store()
        try:
            store.ensure_defaults()

            refresh = store.by_key("metadata_refresh")
            self.assertIsNotNone(refresh)
            self.assertEqual(refresh["kind"], "metadata_refresh")
            self.assertFalse(refresh["enabled"])
            self.assertEqual(refresh["triggers"], [])
        finally:
            db.close()

    def test_default_metadata_tasks_describe_movie_tv_and_music_media(self):
        db, store = self._scheduler_store()
        try:
            store.ensure_defaults()

            missing = store.by_key("metadata_missing")
            upgrade = store.by_key("metadata_upgrade")
            refresh = store.by_key("metadata_refresh")

            self.assertEqual(missing["name"], "Find missing media metadata")
            self.assertIn("album", missing["description"])
            self.assertEqual(upgrade["name"], "Find metadata upgrades")
            self.assertIn("track", upgrade["description"])
            self.assertEqual(refresh["name"], "Refresh media metadata")
            self.assertIn("album", refresh["description"])
            self.assertEqual(
                refresh["optionDefinitions"][0]["label"],
                "Refresh all indexed media metadata",
            )
            self.assertIn("album", refresh["optionDefinitions"][0]["description"])
        finally:
            db.close()

    def test_default_metadata_labels_upgrade_existing_builtins_without_overwriting_edits(
        self,
    ):
        db, store = self._scheduler_store()
        try:
            old_definitions = [
                (
                    "metadata_missing",
                    "Find missing metadata",
                    "Fetch missing provider metadata, artwork, and credits for indexed IDs.",
                    "metadata_missing",
                    1,
                ),
                (
                    "metadata_upgrade",
                    "Find metadata upgrade",
                    "Refetch provider metadata and repair existing metadata that can be improved.",
                    "metadata_upgrade",
                    1,
                ),
                (
                    "metadata_refresh",
                    "Custom metadata task",
                    "Refresh indexed metadata and artwork using the configured sparse rules.",
                    "metadata_refresh",
                    0,
                ),
            ]
            for index, (key, name, description, kind, enabled) in enumerate(
                old_definitions
            ):
                db.execute(
                    "INSERT INTO job_definitions(id,job_key,name,description,kind,enabled,config,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        f"definition-{index}",
                        key,
                        name,
                        description,
                        kind,
                        enabled,
                        "{}",
                        "created",
                        "updated",
                    ),
                )
            store.ensure_defaults()

            self.assertEqual(
                store.by_key("metadata_missing")["name"],
                "Find missing media metadata",
            )
            self.assertEqual(
                store.by_key("metadata_upgrade")["name"],
                "Find metadata upgrades",
            )
            self.assertEqual(
                store.by_key("metadata_refresh")["name"],
                "Custom metadata task",
            )
            self.assertEqual(
                store.by_key("metadata_refresh")["description"],
                "Refresh indexed movie, TV, album, and track metadata and artwork using the configured sparse rules.",
            )
        finally:
            db.close()

    def test_default_bazarr_sync_runs_daily_at_two(self):
        db, store = self._scheduler_store()
        try:
            store.ensure_defaults()

            sync = store.by_key("bazarr_sync")
            self.assertIsNotNone(sync)
            self.assertEqual(sync["kind"], "bazarr_sync")
            self.assertEqual(
                [(item["type"], item.get("time")) for item in sync["triggers"]],
                [("daily", "02:00")],
            )
        finally:
            db.close()

    def test_removes_legacy_library_definition_by_configured_owner(self):
        db, store = self._scheduler_store()
        try:
            db.execute(
                "INSERT INTO job_definitions(id,job_key,name,kind,config,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    "definition-1",
                    "library_delta_verify:library-1",
                    "Scan Library",
                    "library_scan",
                    '{"libraryId":"library-1"}',
                    "created",
                    "updated",
                ),
            )
            db.execute(
                "INSERT INTO job_runs(id,definition_id,kind,created_at) VALUES('run-1','definition-1','library_scan','created')"
            )
            db.execute(
                "INSERT INTO job_schedule_triggers(id,definition_id,trigger_type,created_at,updated_at) VALUES('trigger-1','definition-1','interval','created','updated')"
            )

            store.remove_library_definitions("library-1")

            self.assertEqual(db.execute("SELECT id FROM job_definitions"), [])
            self.assertEqual(db.execute("SELECT id FROM job_runs"), [])
            self.assertEqual(db.execute("SELECT id FROM job_schedule_triggers"), [])
        finally:
            db.close()

    def test_reconciles_legacy_and_orphaned_library_definitions(self):
        db, store = self._scheduler_store()
        try:
            for values in (
                (
                    "legacy",
                    "library_delta_verify:library-1",
                    "Scan Existing",
                    '{"libraryId":"library-1"}',
                ),
                (
                    "orphan",
                    "library_scan:deleted-library",
                    "Scan Deleted",
                    '{"libraryId":"deleted-library"}',
                ),
            ):
                db.execute(
                    "INSERT INTO job_definitions(id,job_key,name,kind,config,created_at,updated_at) VALUES(?,?,?,'library_scan',?,'created','updated')",
                    values,
                )
            db.execute(
                "INSERT INTO job_schedule_triggers(id,definition_id,trigger_type,created_at,updated_at) VALUES('orphan-trigger','orphan','interval','created','updated')"
            )

            store.reconcile_library_definitions(
                [
                    {
                        "id": "library-1",
                        "name": "Existing",
                        "scanIntervalMinutes": 60,
                        "watchEnabled": True,
                    }
                ]
            )

            self.assertEqual(
                db.execute("SELECT id,job_key,config FROM job_definitions ORDER BY id"),
                [
                    (
                        "legacy",
                        "library_scan:library-1",
                        '{"libraryId": "library-1"}',
                    )
                ],
            )
            self.assertEqual(db.execute("SELECT id FROM job_schedule_triggers"), [])
        finally:
            db.close()

    def test_new_run_and_progress_keep_definition_run_pointer_current(self):
        db, store = self._scheduler_store()
        try:
            db.execute(
                "INSERT INTO job_definitions(id,job_key,name,kind,config,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    "definition-1",
                    "metadata_refresh",
                    "Refresh",
                    "metadata_refresh",
                    "{}",
                    "created",
                    "updated",
                ),
            )
            definition = store.definition("definition-1")
            run, created = store.create_or_get_active_run(definition)

            self.assertTrue(created)
            self.assertEqual(
                db.execute(
                    "SELECT last_run_id,last_state FROM job_definitions WHERE id=?",
                    ("definition-1",),
                ),
                [(run["id"], "queued")],
            )

            store.update_run(
                run["id"],
                state="running",
                started_at="started",
                message="Working",
            )
            self.assertEqual(
                db.execute(
                    "SELECT last_run_id,last_run_at,last_state,last_message FROM job_definitions WHERE id=?",
                    ("definition-1",),
                ),
                [(run["id"], "started", "running", "Working")],
            )
        finally:
            db.close()

    def test_dispatch_syncs_definition_when_claiming_run(self):
        db, store = self._scheduler_store()
        try:
            db.execute(
                "INSERT INTO job_definitions(id,job_key,name,kind,config,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    "definition-1",
                    "trickplay_extract",
                    "Extract trickplay",
                    "trickplay_extract",
                    "{}",
                    "created",
                    "updated",
                ),
            )
            db.execute(
                "INSERT INTO job_runs(id,definition_id,kind,state,created_at) VALUES(?,?,?,?,?)",
                (
                    "run-1",
                    "definition-1",
                    "trickplay_extract",
                    "queued",
                    "created",
                ),
            )
            scheduler = JobScheduler.__new__(JobScheduler)
            scheduler.store = store
            scheduler.library_runtime = MagicMock()
            scheduler._schedule_due = lambda: None
            scheduler._library_work_active = lambda: False
            scheduler._metadata_work_active = lambda: False
            scheduler._execute = lambda _run_id: scheduler.stop_event.set()
            scheduler.stop_event = threading.Event()
            scheduler.condition = threading.Condition()
            scheduler.active = set()
            scheduler.active_definitions = set()
            scheduler.cancel_events = {}
            scheduler.worker_threads = {}
            scheduler.active_lock = threading.RLock()
            scheduler.analysis_maintenance = set()

            scheduler._dispatch()

            self.assertEqual(
                db.execute(
                    "SELECT last_run_id,last_state,last_message FROM job_definitions WHERE id=?",
                    ("definition-1",),
                ),
                [("run-1", "running", "Starting task")],
            )
        finally:
            db.close()

    def test_library_job_status_updates_scheduler_definition(self):
        db, store = self._scheduler_store()
        try:
            db.execute(
                "INSERT INTO job_definitions(id,job_key,name,kind,config,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    "definition-1",
                    "library_scan:library-1",
                    "Scan",
                    "library_scan",
                    '{"libraryId":"library-1"}',
                    "created",
                    "updated",
                ),
            )
            scheduler = JobScheduler.__new__(JobScheduler)
            scheduler.store = store
            scheduler._on_library_job_status(
                {
                    "id": "library-job-1",
                    "libraryId": "library-1",
                    "kind": "scan",
                    "state": "completed_with_warnings",
                    "message": "Indexed 10 entries",
                    "createdAt": "created",
                    "startedAt": "started",
                }
            )

            self.assertEqual(
                db.execute(
                    "SELECT last_run_id,last_run_at,last_state,last_message FROM job_definitions WHERE id=?",
                    ("definition-1",),
                ),
                [
                    (
                        "library-job-1",
                        "started",
                        "completed_with_warnings",
                        "Indexed 10 entries",
                    )
                ],
            )
        finally:
            db.close()


class JobLockingTest(unittest.TestCase):
    def setUp(self):
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        self.db.execute(
            "CREATE TABLE job_definitions (id TEXT PRIMARY KEY, last_state TEXT, last_message TEXT, updated_at TEXT)"
        )
        self.db.execute(
            "CREATE TABLE job_runs (id TEXT PRIMARY KEY, definition_id TEXT, library_id TEXT, kind TEXT, state TEXT NOT NULL DEFAULT 'queued', progress_current INTEGER NOT NULL DEFAULT 0, progress_total INTEGER NOT NULL DEFAULT 0, message TEXT, error TEXT, error_details TEXT, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, thread_name TEXT)"
        )
        self.store = JobStore.__new__(JobStore)
        self.store.db = self.db

    def tearDown(self):
        self.db.close()

    def test_each_task_gets_one_active_run_without_blocking_other_tasks(self):
        first = {"id": "task-1", "kind": "metadata_refresh", "config": {}}
        second = {"id": "task-2", "kind": "metadata_refresh", "config": {}}
        self.db.execute("INSERT INTO job_definitions(id) VALUES('task-1')")
        self.db.execute("INSERT INTO job_definitions(id) VALUES('task-2')")

        first_run, first_created = self.store.create_or_get_active_run(first)
        duplicate, duplicate_created = self.store.create_or_get_active_run(first)
        second_run, second_created = self.store.create_or_get_active_run(second)

        self.assertTrue(first_created)
        self.assertFalse(duplicate_created)
        self.assertEqual(duplicate["id"], first_run["id"])
        self.assertTrue(second_created)
        self.assertNotEqual(second_run["id"], first_run["id"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM job_runs")[0][0], 2)

    def test_metadata_tasks_are_serialized_across_definitions(self):
        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.store = self.store
        scheduler.active_lock = threading.RLock()
        self.db.execute(
            "INSERT INTO job_runs(id,definition_id,kind,state,created_at) "
            "VALUES('metadata-run','task-1','metadata_missing','running','now')"
        )

        self.assertTrue(scheduler._metadata_work_active())
        self.db.execute("UPDATE job_runs SET state='completed'")
        self.assertFalse(scheduler._metadata_work_active())


class CatalogWorkCoordinatorTest(unittest.TestCase):
    def test_metadata_waits_for_inventory_and_blocks_new_inventory(self):
        coordinator = CatalogWorkCoordinator()
        coordinator.acquire_inventory()
        metadata_acquired = threading.Event()

        def acquire_metadata():
            coordinator.acquire_metadata()
            metadata_acquired.set()

        worker = threading.Thread(target=acquire_metadata)
        worker.start()
        self.assertFalse(metadata_acquired.wait(0.05))
        self.assertFalse(coordinator.can_start_inventory())

        coordinator.release_inventory()
        self.assertTrue(metadata_acquired.wait(1))
        self.assertFalse(coordinator.can_start_inventory())
        coordinator.release_metadata()
        worker.join(timeout=1)
        self.assertTrue(coordinator.can_start_inventory())

    def test_metadata_recovery_releases_lock_for_nested_reconcile(self):
        coordinator = CatalogWorkCoordinator()
        coordinator.acquire_metadata()
        job = MetadataMissingJob.__new__(MetadataMissingJob)
        job.catalog_work_coordinator = coordinator

        with job._suspend_metadata_catalog_lock():
            self.assertTrue(coordinator.can_start_inventory())

        self.assertFalse(coordinator.can_start_inventory())
        coordinator.release_metadata()
        self.assertTrue(coordinator.can_start_inventory())

    def test_metadata_suspension_blocks_other_metadata_but_allows_inventory(self):
        coordinator = CatalogWorkCoordinator()
        coordinator.acquire_metadata()
        metadata_started = threading.Event()

        def wait_for_metadata():
            coordinator.acquire_metadata()
            metadata_started.set()
            coordinator.release_metadata()

        waiter = threading.Thread(target=wait_for_metadata)
        waiter.start()
        try:
            self.assertFalse(metadata_started.wait(0.05))
            with coordinator.suspend_metadata():
                self.assertTrue(coordinator.can_start_inventory())
                coordinator.acquire_inventory()
                coordinator.release_inventory()
                self.assertFalse(metadata_started.is_set())
            coordinator.release_metadata()
            self.assertTrue(metadata_started.wait(1))
        finally:
            coordinator.release_metadata()
            waiter.join(timeout=1)
        self.assertFalse(waiter.is_alive())

    def test_metadata_catalog_jobs_are_exclusive_but_music_repair_is_nested_scan(self):
        self.assertTrue(
            {"metadata_missing", "metadata_upgrade", "metadata_refresh"}
            <= CATALOG_EXCLUSIVE_KINDS
        )
        self.assertIn("metadata_cleanup", CATALOG_EXCLUSIVE_KINDS)
        self.assertNotIn("music_catalog_repair", CATALOG_EXCLUSIVE_KINDS)


class CatalogWorkSchedulerTest(unittest.TestCase):
    @staticmethod
    def _scheduler(kind):
        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.store = MagicMock()
        scheduler.store.db.execute.side_effect = [
            [(0, "options")],
            [("run-1", "definition-1", kind, "{}", "Catalog task", "{}")],
            [],
        ]
        scheduler.store.definition.return_value = {
            "id": "definition-1",
            "kind": kind,
            "config": {},
            "name": "Catalog task",
        }
        scheduler.library_runtime = MagicMock()
        scheduler.catalog_work_coordinator = CatalogWorkCoordinator()
        scheduler.cancel_events = {"run-1": threading.Event()}
        scheduler.active = {"run-1"}
        scheduler.active_definitions = {"definition-1"}
        scheduler.worker_threads = {"run-1": threading.current_thread()}
        scheduler.active_lock = threading.RLock()
        scheduler.stop_event = threading.Event()
        scheduler.condition = threading.Condition()
        return scheduler

    def test_metadata_refresh_waits_for_inventory_before_running(self):
        scheduler = self._scheduler("metadata_refresh")
        coordinator = scheduler.catalog_work_coordinator
        coordinator.acquire_inventory()
        body_started = threading.Event()

        with patch("app.jobs.MetadataRefreshJob") as job_class:

            def run(*args, **kwargs):
                body_started.set()

            job_class.return_value.run.side_effect = run
            worker = threading.Thread(target=scheduler._execute, args=("run-1",))
            worker.start()
            self.assertFalse(body_started.wait(0.05))
            coordinator.release_inventory()
            self.assertTrue(body_started.wait(1))
            worker.join(timeout=1)

        self.assertFalse(worker.is_alive())
        self.assertTrue(coordinator.can_start_inventory())

    def test_metadata_failure_releases_catalog_lock(self):
        scheduler = self._scheduler("metadata_upgrade")
        coordinator = scheduler.catalog_work_coordinator

        with patch("app.jobs.MetadataUpgradeJob") as job_class:
            job_class.return_value.run.side_effect = RuntimeError("provider failed")
            scheduler._execute("run-1")

        self.assertTrue(coordinator.can_start_inventory())


class BazarrTaskQueueTest(unittest.TestCase):
    def test_manual_bazarr_task_creates_active_run(self):
        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.store = MagicMock()
        scheduler.condition = threading.Condition()
        definition = {
            "id": "bazarr-definition",
            "kind": "bazarr_sync",
            "config": {},
        }
        run = {"id": "bazarr-run", "state": "queued"}
        scheduler.store.definition.return_value = definition
        scheduler.store.create_or_get_active_run.return_value = (run, True)

        result = scheduler.run_now("bazarr-definition")

        self.assertEqual(result, run)
        scheduler.store.create_or_get_active_run.assert_called_once_with(
            definition, options=None
        )

    def test_bazarr_task_dispatches_the_local_job_class(self):
        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.store = MagicMock()
        scheduler.store.db.execute.side_effect = [
            [(0, "name")],
            [
                (
                    "bazarr-run",
                    "bazarr-definition",
                    "bazarr_sync",
                    "{}",
                    "Sync Bazarr mappings",
                    None,
                )
            ],
            [("bazarr-definition",)],
        ]
        scheduler.store.definition.return_value = {
            "id": "bazarr-definition",
            "kind": "bazarr_sync",
            "config": {},
            "name": "Sync Bazarr mappings",
        }
        scheduler.cancel_events = {"bazarr-run": threading.Event()}
        scheduler.active = {"bazarr-run"}
        scheduler.active_definitions = {"bazarr-definition"}
        scheduler.worker_threads = {"bazarr-run": threading.current_thread()}
        scheduler.active_lock = threading.RLock()
        scheduler.stop_event = threading.Event()

        with patch("app.jobs.BazarrSyncJob") as job_class:
            scheduler._execute("bazarr-run")

        job_class.assert_called_once_with(scheduler.store)
        job_class.return_value.run.assert_called_once()
        self.assertEqual(job_class.return_value.run.call_args.args[0], "bazarr-run")
        self.assertTrue(callable(job_class.return_value.run.call_args.args[1]))
        scheduler.store.update_run.assert_not_called()


class AnalysisCapacityTest(unittest.TestCase):
    def test_intro_outro_and_trickplay_analysis_jobs_can_run_together(self):
        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.store = MagicMock()
        scheduler.library_runtime = MagicMock()
        scheduler.library_runtime.has_active_inventory_jobs.return_value = False
        barrier = threading.Barrier(2)
        errors = []

        class Worker:
            @staticmethod
            def run(run_id, store, should_terminate):
                barrier.wait(timeout=2)

        def run(kind):
            try:
                with patch("app.jobs.active_requests", return_value=0):
                    scheduler._run_analysis(kind, kind, Worker(), lambda: False)
            except Exception as error:
                errors.append(error)

        first = threading.Thread(target=run, args=("intro_outro_detect",))
        second = threading.Thread(target=run, args=("trickplay_extract",))
        first.start()
        second.start()
        first.join(timeout=3)
        second.join(timeout=3)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])

    def test_analysis_waits_for_active_library_work(self):
        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.store = MagicMock()
        scheduler.library_runtime = MagicMock()
        scheduler.library_runtime.has_active_inventory_jobs.side_effect = [True, False]
        started = threading.Event()

        class Worker:
            @staticmethod
            def run(run_id, store, should_terminate):
                started.set()

        with patch("app.jobs.active_requests", return_value=0):
            scheduler._run_analysis(
                "run-1", "trickplay_extract", Worker(), lambda: False
            )

        self.assertTrue(started.is_set())
        self.assertEqual(
            scheduler.library_runtime.has_active_inventory_jobs.call_count, 2
        )


class AnalysisMaintenanceTest(unittest.TestCase):
    @staticmethod
    def _scheduler():
        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.active_lock = threading.RLock()
        scheduler.condition = threading.Condition()
        scheduler.active = set()
        scheduler.analysis_maintenance = set()
        return scheduler

    def test_maintenance_terminates_runs_before_cleanup(self):
        scheduler = self._scheduler()
        scheduler._active_analysis_runs = MagicMock(
            side_effect=[[("run-1", "definition-1")], []]
        )
        scheduler.terminate = MagicMock()
        cleanup = MagicMock(return_value={"removed": 1})

        result = scheduler.run_analysis_maintenance(
            "trickplay_extract", cleanup, timeout=1
        )

        self.assertEqual(result, {"removed": 1})
        scheduler.terminate.assert_called_once_with("definition-1", "run-1")
        cleanup.assert_called_once_with()
        self.assertEqual(scheduler.analysis_maintenance, set())

    def test_maintenance_times_out_without_running_cleanup(self):
        scheduler = self._scheduler()
        scheduler._active_analysis_runs = MagicMock(
            return_value=[("run-1", "definition-1")]
        )
        scheduler.terminate = MagicMock()
        cleanup = MagicMock()

        with self.assertRaises(AnalysisMaintenanceTimeout):
            scheduler.run_analysis_maintenance("intro_outro_detect", cleanup, timeout=0)

        cleanup.assert_not_called()
        scheduler.terminate.assert_called_once_with("definition-1", "run-1")
        self.assertEqual(scheduler.analysis_maintenance, set())


class JobSchedulerShutdownTest(unittest.TestCase):
    def test_stop_signals_and_joins_active_workers(self):
        scheduler = JobScheduler.__new__(JobScheduler)
        scheduler.store = MagicMock()
        scheduler.stop_event = threading.Event()
        scheduler.condition = threading.Condition()
        scheduler.thread = None
        scheduler.active_lock = threading.RLock()
        cancel_event = threading.Event()
        scheduler.cancel_events = {"run-1": cancel_event}
        scheduler.worker_threads = {}

        finished = threading.Event()

        def worker():
            cancel_event.wait(timeout=2)
            finished.set()
            with scheduler.active_lock:
                scheduler.worker_threads.pop("run-1", None)

        thread = threading.Thread(target=worker)
        scheduler.worker_threads["run-1"] = thread
        thread.start()

        scheduler.stop(timeout=1)

        self.assertTrue(finished.is_set())
        self.assertFalse(thread.is_alive())
        cancel_event.wait(timeout=0)
        scheduler.store.update_run.assert_called_once_with(
            "run-1",
            state="terminating",
            message="Termination requested during Orchestrator shutdown",
        )


if __name__ == "__main__":
    unittest.main()
