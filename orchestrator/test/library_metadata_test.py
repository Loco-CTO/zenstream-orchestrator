import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from api.zenstream import library_routes
from app.catalog import Catalog
from app.database import DatabaseHandler
from app.library import (
    EPISODE_RE,
    QUICK_FINGERPRINT_SAMPLE_SIZE,
    AudioTags,
    FairMetadataExecutor,
    LibraryRuntime,
    LibraryScanner,
    LibraryStore,
    _audio_inventory_fingerprint,
    _audio_tag_key,
    _inventory_query,
    _LibraryChangeHandler,
    _MoveFile,
    _music_filename_parts,
    _music_local_document,
    _music_primary_artist_credit,
    _pair_moved_files,
    _quick_fingerprint,
    _SidecarStatWorker,
    _top_level_key,
    guess_media,
    normalized_path,
    parse_audio_inventory,
    parse_audio_tags,
    parse_nfo_ids,
    parse_nfo_metadata,
    provider_ids,
    sidecar_display_title,
)
from app.library_cleanup import cleanup_entities, cleanup_library, cleanup_orphans
from app.metadata_services import MetadataSearchProjection
from app.models.metadata import (
    IMAGE_LANGUAGE_SCHEMA,
    MetadataCache,
    MetadataLanguageSettings,
)
from app.providers import (
    BANNER,
    PRIMARY,
    MetadataService,
    ProviderError,
    ProviderLanguageCatalog,
    ProviderNotFoundError,
    TMDBClient,
    TVDBClient,
    _select_match,
    _tvdb_children,
    _tvdb_images,
    choose_image,
)
from watchdog.events import DirMovedEvent, FileModifiedEvent


class _JsonRequest:
    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload


class LibraryMetadataTest(unittest.TestCase):
    @staticmethod
    def test_calendar_link_maintenance_is_best_effort():
        scanner = LibraryScanner.__new__(LibraryScanner)

        with patch("app.calendar.CalendarSyncService") as service_type:
            service_type.return_value.reconcile_catalog_links.return_value = 1
            scanner._refresh_calendar_links("library-1", "job-1")
            service_type.return_value.reconcile_catalog_links.assert_called_once_with(
                "library-1"
            )

        with patch("app.calendar.CalendarSyncService") as service_type:
            service_type.return_value.reconcile_catalog_links.side_effect = (
                RuntimeError("calendar unavailable")
            )
            scanner._refresh_calendar_links("library-1", "job-1")

    def test_scan_only_reconciles_calendar_links_after_success(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MagicMock()
            store.db.execute.return_value = []
            store.get.return_value = {
                "id": "library-1",
                "name": "Movies",
                "type": "movies",
                "directory": directory,
            }
            scanner = LibraryScanner(store)
            scanner._scan_movies = MagicMock(return_value=0)
            scanner._reconcile_moved_entities = MagicMock()
            scanner._prune_rejected_entities = MagicMock(return_value=set())
            scanner._prune_missing_entities = MagicMock(return_value=set())
            scanner._flush_publications = MagicMock()
            scanner._refresh_catalog_after_cleanup = MagicMock()
            scanner._refresh_calendar_links = MagicMock()
            scanner._start_heartbeat = MagicMock()
            scanner._stop_heartbeat = MagicMock()

            with (
                patch("app.library.LocalArtworkCache"),
                patch("app.trickplay.TrickplayStore"),
                patch("app.intro_outro.IntroOutroStore") as intro_outro_type,
            ):
                intro_outro_type.return_value.settings.return_value = {
                    "scanOnAdded": False
                }
                scanner.scan("library-1", "job-1", lambda: False)
                scanner._refresh_calendar_links.assert_called_once_with(
                    "library-1", "job-1"
                )

                scanner._refresh_calendar_links.reset_mock()
                scanner._scan_movies.side_effect = RuntimeError("scan failed")
                with self.assertRaises(RuntimeError):
                    scanner.scan("library-1", "job-2", lambda: False)
                scanner._refresh_calendar_links.assert_not_called()

                scanner._scan_movies.side_effect = None
                scanner._refresh_calendar_links.reset_mock()
                scanner.scan("library-1", "job-3", lambda: True)
                scanner._refresh_calendar_links.assert_not_called()

    @staticmethod
    def test_successful_tv_scan_queues_bazarr_mapping_sync():
        with tempfile.TemporaryDirectory() as directory:
            store = MagicMock()
            store.db.execute.return_value = []
            store.get.return_value = {
                "id": "library-1",
                "name": "TV",
                "type": "tv_series",
                "directory": directory,
            }
            scanner = LibraryScanner(store)

            def scan_series(*_args, **_kwargs):
                scanner._scan_delta["content_changed"].add("episode-1")
                return 0

            scanner._scan_series = MagicMock(side_effect=scan_series)
            scanner._reconcile_moved_entities = MagicMock()
            scanner._prune_rejected_entities = MagicMock(return_value=set())
            scanner._prune_missing_entities = MagicMock(return_value=set())
            scanner._flush_publications = MagicMock()
            scanner._refresh_catalog_after_cleanup = MagicMock()
            scanner._refresh_calendar_links = MagicMock()
            scanner._start_heartbeat = MagicMock()
            scanner._stop_heartbeat = MagicMock()

            with (
                patch("app.library.LocalArtworkCache"),
                patch("app.trickplay.TrickplayStore"),
                patch("app.intro_outro.IntroOutroStore") as intro_outro_type,
                patch("app.jobs.scheduler") as scheduler,
            ):
                intro_outro_type.return_value.settings.return_value = {
                    "scanOnAdded": False
                }
                scanner.scan("library-1", "job-1", lambda: False)

            scheduler.enqueue_bazarr_sync.assert_called_once_with()

    @staticmethod
    def test_successful_movie_scan_queues_bazarr_mapping_sync():
        with tempfile.TemporaryDirectory() as directory:
            store = MagicMock()
            store.db.execute.return_value = []
            store.get.return_value = {
                "id": "library-1",
                "name": "Movies",
                "type": "movies",
                "directory": directory,
            }
            scanner = LibraryScanner(store)

            def scan_movies(*_args, **_kwargs):
                scanner._scan_delta["content_changed"].add("movie-1")
                return 0

            scanner._scan_movies = MagicMock(side_effect=scan_movies)
            scanner._reconcile_moved_entities = MagicMock()
            scanner._prune_rejected_entities = MagicMock(return_value=set())
            scanner._prune_missing_entities = MagicMock(return_value=set())
            scanner._flush_publications = MagicMock()
            scanner._refresh_catalog_after_cleanup = MagicMock()
            scanner._refresh_calendar_links = MagicMock()
            scanner._start_heartbeat = MagicMock()
            scanner._stop_heartbeat = MagicMock()

            with (
                patch("app.library.LocalArtworkCache"),
                patch("app.trickplay.TrickplayStore"),
                patch("app.intro_outro.IntroOutroStore") as intro_outro_type,
                patch("app.jobs.scheduler") as scheduler,
            ):
                intro_outro_type.return_value.settings.return_value = {
                    "scanOnAdded": False
                }
                scanner.scan("library-1", "job-1", lambda: False)

            scheduler.enqueue_bazarr_sync.assert_called_once_with()

    @staticmethod
    def test_unchanged_scan_does_not_queue_bazarr_mapping_sync():
        with tempfile.TemporaryDirectory() as directory:
            store = MagicMock()
            store.db.execute.return_value = []
            store.get.return_value = {
                "id": "library-1",
                "name": "Movies",
                "type": "movies",
                "directory": directory,
            }
            scanner = LibraryScanner(store)
            scanner._scan_movies = MagicMock(return_value=0)
            scanner._reconcile_moved_entities = MagicMock()
            scanner._prune_rejected_entities = MagicMock(return_value=set())
            scanner._prune_missing_entities = MagicMock(return_value=set())
            scanner._flush_publications = MagicMock()
            scanner._refresh_catalog_after_cleanup = MagicMock()
            scanner._refresh_calendar_links = MagicMock()
            scanner._start_heartbeat = MagicMock()
            scanner._stop_heartbeat = MagicMock()

            with (
                patch("app.library.LocalArtworkCache"),
                patch("app.trickplay.TrickplayStore"),
                patch("app.intro_outro.IntroOutroStore") as intro_outro_type,
                patch("app.jobs.scheduler") as scheduler,
            ):
                intro_outro_type.return_value.settings.return_value = {
                    "scanOnAdded": False
                }
                scanner.scan("library-1", "job-1", lambda: False)

            scheduler.enqueue_bazarr_sync.assert_not_called()

    @staticmethod
    def test_subtitle_only_scan_does_not_queue_bazarr_mapping_sync():
        with tempfile.TemporaryDirectory() as directory:
            store = MagicMock()
            store.db.execute.return_value = []
            store.get.return_value = {
                "id": "library-1",
                "name": "TV",
                "type": "tv_series",
                "directory": directory,
            }
            scanner = LibraryScanner(store)

            def scan_series(*_args, **_kwargs):
                scanner._scan_delta["changed"].add("episode-1")
                return 0

            scanner._scan_series = MagicMock(side_effect=scan_series)
            scanner._reconcile_moved_entities = MagicMock()
            scanner._prune_rejected_entities = MagicMock(return_value=set())
            scanner._prune_missing_entities = MagicMock(return_value=set())
            scanner._flush_publications = MagicMock()
            scanner._refresh_catalog_after_cleanup = MagicMock()
            scanner._refresh_calendar_links = MagicMock()
            scanner._start_heartbeat = MagicMock()
            scanner._stop_heartbeat = MagicMock()

            with (
                patch("app.library.LocalArtworkCache"),
                patch("app.trickplay.TrickplayStore"),
                patch("app.intro_outro.IntroOutroStore") as intro_outro_type,
                patch("app.jobs.scheduler") as scheduler,
            ):
                intro_outro_type.return_value.settings.return_value = {
                    "scanOnAdded": False
                }
                scanner.scan("library-1", "job-1", lambda: False)

            scheduler.enqueue_bazarr_sync.assert_not_called()

    @staticmethod
    def test_removed_media_queues_bazarr_mapping_sync():
        with tempfile.TemporaryDirectory() as directory:
            store = MagicMock()
            store.db.execute.return_value = []
            store.get.return_value = {
                "id": "library-1",
                "name": "Movies",
                "type": "movies",
                "directory": directory,
            }
            scanner = LibraryScanner(store)
            scanner._scan_movies = MagicMock(return_value=0)
            scanner._reconcile_moved_entities = MagicMock()
            scanner._prune_rejected_entities = MagicMock(return_value=set())
            scanner._prune_missing_entities = MagicMock(return_value={"movie-1"})
            scanner._flush_publications = MagicMock()
            scanner._refresh_catalog_after_cleanup = MagicMock()
            scanner._refresh_calendar_links = MagicMock()
            scanner._start_heartbeat = MagicMock()
            scanner._stop_heartbeat = MagicMock()

            with (
                patch("app.library.LocalArtworkCache"),
                patch("app.trickplay.TrickplayStore"),
                patch("app.intro_outro.IntroOutroStore") as intro_outro_type,
                patch("app.jobs.scheduler") as scheduler,
            ):
                intro_outro_type.return_value.settings.return_value = {
                    "scanOnAdded": False
                }
                scanner.scan("library-1", "job-1", lambda: False)

            scheduler.enqueue_bazarr_sync.assert_called_once_with()

    def test_fair_metadata_executor_bounds_head_of_line_work_per_library(self):
        executor = FairMetadataExecutor(max_workers=1)
        started = threading.Event()
        release = threading.Event()
        order = []

        def first():
            order.append("a1")
            started.set()
            release.wait(2)

        first_future = executor.submit("library-a", first)
        self.assertTrue(started.wait(1))
        futures = [
            executor.submit("library-a", lambda: order.append("a2")),
            executor.submit("library-a", lambda: order.append("a3")),
            executor.submit("library-b", lambda: order.append("b1")),
        ]
        release.set()
        first_future.result(2)
        for future in futures:
            future.result(2)

        self.assertLess(order.index("b1"), order.index("a3"))

    @staticmethod
    def test_movie_resolution_publishes_root_after_metadata():
        scanner = LibraryScanner.__new__(LibraryScanner)
        scanner._resolve_movie_row = MagicMock()
        scanner._publish_root = MagicMock()

        scanner._resolve_movie_and_publish(
            "library-1",
            ("movie-1", "movie", "Movie", None, None),
            "job-1",
            lambda: False,
            1,
            1,
        )

        scanner._resolve_movie_row.assert_called_once()
        scanner._publish_root.assert_called_once_with("movie-1")

    @staticmethod
    def test_scanner_locale_ingest_materializes_assets_inline():
        service = MagicMock()
        ingest = MagicMock()
        ingest.locales.return_value = ["en", "ja"]
        with patch(
            "app.metadata_services.MetadataIngestService", return_value=ingest
        ) as ingest_type:
            LibraryScanner._fetch_configured_locales(
                service, "tmdb", "movie", "123", required=True
            )

        ingest_type.assert_called_once_with(service, background_assets=False)
        ingest.ingest_locales.assert_called_once_with(
            "tmdb", "movie", "123", ["en", "ja"], force=False
        )

    def test_explicit_movie_identity_is_materialized_before_scan_advances(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "A [tmdbid-1]"
                second = root / "B [tmdbid-2]"
                first.mkdir()
                second.mkdir()
                (first / "A.mkv").touch()
                (second / "B.mkv").touch()
                self._prepare_incremental_scan(scanner)
                order = []

                def resolve_and_publish(_library, row, *_args):
                    order.append(row[2])

                with (
                    patch.object(
                        scanner,
                        "_resolve_movie_and_publish",
                        side_effect=resolve_and_publish,
                    ) as resolve,
                    patch.object(scanner, "_publish_root") as publish,
                ):
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)

                self.assertEqual(order, ["A [tmdbid-1]", "B [tmdbid-2]"])
                self.assertEqual(resolve.call_count, 2)
                publish.assert_not_called()
        finally:
            db.close()

    def test_child_metadata_failure_does_not_skip_later_siblings(self):
        db, scanner = self._scanner_db()
        try:
            for entity_id, episode_number in (("episode-1", 1), ("episode-2", 2)):
                db.execute(
                    "INSERT INTO library_entities(id,library_id,parent_id,entity_type,relative_path,season_number,episode_number,created_at,updated_at,match_status) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        entity_id,
                        "library-1",
                        "season-1",
                        "episode",
                        f"Series/Season 1/Episode {episode_number}.mkv",
                        1,
                        episode_number,
                        "now",
                        "now",
                        "matched",
                    ),
                )
                db.execute(
                    "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                    (entity_id, "tvdb", "episode", str(100 + episode_number), 1),
                )
            scanner._scan_seen_ids = {"episode-1", "episode-2"}
            scanner._scan_created_ids = ["episode-1", "episode-2"]
            scanner._scan_provider_identity_changed = set()
            scanner._scan_delta = {"content_changed": set()}
            ingest = MagicMock()
            ingest.locales.return_value = ["en"]
            ingest.ingest_locales.side_effect = [
                OSError("disconnect"),
                {"en": {"title": "Episode 2"}},
            ]

            with (
                patch.object(
                    scanner,
                    "_metadata_candidates",
                    return_value={"episode-1", "episode-2"},
                ),
                patch(
                    "app.metadata_services.MetadataIngestService", return_value=ingest
                ),
                patch.object(scanner, "_persist_normalized_ids"),
                patch.object(scanner, "_persist_child_ids"),
            ):
                scanner._seed_all_children(
                    "library-1",
                    MagicMock(),
                    "job-1",
                    lambda: False,
                    parent_id="season-1",
                )

            states = dict(
                db.execute(
                    "SELECT id,match_status FROM library_entities WHERE id IN ('episode-1','episode-2')"
                )
            )
            self.assertEqual(states["episode-1"], "failed")
            self.assertEqual(states["episode-2"], "matched")
            self.assertEqual(ingest.ingest_locales.call_count, 2)
        finally:
            db.close()

    def test_scan_failure_persists_durable_locale_repairs(self):
        db, scanner = self._scanner_db()
        try:
            db.execute(
                "CREATE TABLE enrichment_queue(id TEXT PRIMARY KEY,entity_id TEXT,library_id TEXT,kind TEXT,locale TEXT,priority INTEGER,state TEXT,attempts INTEGER,next_attempt_at TEXT,lease_owner TEXT,lease_expires_at TEXT,source_job_id TEXT,error TEXT,created_at TEXT,updated_at TEXT,UNIQUE(entity_id,kind,locale))"
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,parent_id,entity_type,relative_path,created_at,updated_at,match_status) VALUES('movie-1','library-1',NULL,'movie','Movie','now','now','failed')"
            )

            scanner._queue_metadata_repair(
                "movie-1",
                "library-1",
                "job-1",
                "transport failure",
                ["en", "ja"],
            )
            scanner._queue_metadata_repair(
                "movie-1",
                "library-1",
                "job-2",
                "retry failure",
                ["en", "ja"],
            )

            rows = db.execute(
                "SELECT locale,state,attempts,source_job_id,error FROM enrichment_queue ORDER BY locale"
            )
            self.assertEqual(
                rows,
                [
                    ("en", "retry", 2, "job-2", "retry failure"),
                    ("ja", "retry", 2, "job-2", "retry failure"),
                ],
            )
        finally:
            db.close()

    def test_metadata_languages_normalize_without_forcing_english(self):
        self.assertEqual(
            MetadataLanguageSettings.normalize(["ja", "zh_tw", "en", "ja"]),
            ["ja", "zh-TW", "en"],
        )
        self.assertEqual(
            MetadataLanguageSettings.normalize(["ja", "zh_tw"]), ["ja", "zh-TW"]
        )
        with self.assertRaises(ValueError):
            MetadataLanguageSettings.normalize([])

    def test_normalized_path_accepts_literal_windows_yen_separators(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Media Library" / "Movie"
            target.mkdir(parents=True)
            literal_yen_path = str(target).replace("\\", "\u00a5")

            self.assertEqual(
                normalized_path(literal_yen_path),
                os.path.normcase(os.path.normpath(str(target))),
            )

    @staticmethod
    def _scanner_db():
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, library_id TEXT NOT NULL, parent_id TEXT, entity_type TEXT NOT NULL, relative_path TEXT, season_number INTEGER, episode_number INTEGER, episode_end_number INTEGER, disc_number INTEGER, track_number INTEGER, created_at TEXT, updated_at TEXT, match_status TEXT DEFAULT 'unresolved', match_confidence REAL, match_method TEXT, UNIQUE(library_id, entity_type, relative_path))"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER, PRIMARY KEY(entity_id, provider, identifier_type))"
        )
        db.execute(
            "CREATE TABLE media_files (id TEXT PRIMARY KEY, entity_id TEXT, relative_path TEXT, role TEXT, language TEXT, flags TEXT, size INTEGER, modified_ns INTEGER, quick_fingerprint TEXT, UNIQUE(entity_id, relative_path, role))"
        )
        db.execute(
            "CREATE TABLE library_jobs (id TEXT PRIMARY KEY, library_id TEXT, kind TEXT, state TEXT, progress_current INTEGER DEFAULT 0, progress_total INTEGER DEFAULT 0, message TEXT)"
        )
        db.execute(
            "CREATE TABLE collection_members (collection_entity_id TEXT, source_entity_id TEXT, position INTEGER)"
        )
        db.execute(
            "CREATE TABLE metadata_hydration_requests (entity_id TEXT, locale TEXT)"
        )
        db.execute(
            "CREATE TABLE metadata_cache (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT)"
        )
        db.execute(
            "CREATE TABLE metadata_images (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, image_type TEXT, image_url TEXT, local_path TEXT)"
        )
        db.execute(
            "INSERT INTO library_jobs(id, library_id, kind, state) VALUES('job-1','library-1','scan','queued')"
        )
        store = LibraryStore.__new__(LibraryStore)
        store.db = db
        return db, LibraryScanner(store)

    @staticmethod
    def _prepare_incremental_scan(scanner):
        scanner._scan_seen_ids = set()
        scanner._scan_created_ids = []
        scanner._scan_delta = {
            "added": set(),
            "changed": set(),
            "content_changed": set(),
            "unchanged": set(),
            "removed": set(),
        }
        scanner._scan_provider_identity_changed = set()
        scanner._scan_rejected_ids = set()
        scanner._scan_reconciled_ids = set()
        scanner._scan_refresh_root_ids = set()
        scanner._scan_complete = False

    @staticmethod
    def _enable_music_inventory(db):
        db.execute(
            "CREATE TABLE music_file_inventory ("
            "library_id TEXT NOT NULL,path_key TEXT NOT NULL,"
            "relative_path TEXT NOT NULL,entity_id TEXT,size INTEGER NOT NULL,"
            "modified_ns INTEGER NOT NULL,tag_snapshot_version INTEGER NOT NULL,"
            "tag_fingerprint TEXT NOT NULL,tag_payload TEXT NOT NULL,"
            "group_key TEXT NOT NULL,updated_at TEXT NOT NULL,"
            "PRIMARY KEY(library_id,path_key))"
        )

    @staticmethod
    def _enable_music_identity_keys(db):
        db.execute(
            "CREATE TABLE music_identity_keys ("
            "entity_id TEXT NOT NULL,library_id TEXT NOT NULL,"
            "entity_type TEXT NOT NULL,identity_key TEXT NOT NULL,"
            "identity_source TEXT NOT NULL,identity_version INTEGER NOT NULL DEFAULT 1,"
            "updated_at TEXT NOT NULL,"
            "PRIMARY KEY(entity_id,entity_type,identity_key))"
        )

    @staticmethod
    def _finish_incremental_scan(scanner, library_id, root):
        scanner._reconcile_moved_entities(library_id, root)
        scanner._prune_rejected_entities()
        scanner._prune_missing_entities(library_id, root)

    @staticmethod
    def _finish_targeted_scan(scanner, library_id, root, targets):
        scanner._reconcile_moved_entities(library_id, root, targets)
        scanner._prune_rejected_entities(targets)
        scanner._prune_missing_entities(library_id, root, targets=targets)

    def test_file_scan_stages_never_persist_writer_updates(self):
        db, scanner = self._scanner_db()
        try:
            scanner.store.update_job = MagicMock()
            for index in range(20):
                scanner._set_stage(
                    "job-1",
                    f"Inspecting file-{index}",
                    persist=False,
                    entityId="entity-1",
                    path=f"file-{index}",
                )
            self.assertEqual(scanner.store.update_job.call_count, 0)

            scanner._set_stage(
                "job-1",
                "Indexing series",
            )
            self.assertEqual(scanner.store.update_job.call_count, 1)
        finally:
            db.close()

    def test_music_metadata_worker_stage_records_progress(self):
        db, scanner = self._scanner_db()
        try:
            scanner._music_metadata_worker_mode = True
            scanner._music_metadata_progress = []

            scanner._set_stage(
                "job-1",
                "Resolving music album 1",
                entityId="release-1",
                current=0,
                total=1,
            )

            self.assertEqual(len(scanner._music_metadata_progress), 1)
            job_id, update = scanner._music_metadata_progress[0]
            self.assertEqual(job_id, "job-1")
            self.assertEqual(update["message"], "Resolving music album 1 · 0/1")
            self.assertEqual(update["progress_stage_current"], 0)
            self.assertEqual(update["progress_stage_total"], 1)
        finally:
            db.close()

    def test_movie_year_filters_use_same_nfo_fallback_in_both_catalog_paths(self):
        db, scanner = self._scanner_db()
        self.addCleanup(db.close)
        for statement in (
            "CREATE TABLE catalog_search(entity_id TEXT,library_id TEXT,locale TEXT,title TEXT)",
            "CREATE TABLE catalog_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,PRIMARY KEY(gram,entity_id,locale))",
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER DEFAULT 1,PRIMARY KEY(entity_id,locale))",
            "CREATE TABLE catalog_entity_summary(entity_id TEXT, added_sort_ns INTEGER,last_added_sort_ns INTEGER)",
        ):
            db.execute(statement)
        movies = {
            "Malformed": "<year>Unknown</year><premiered>2020-03-12</premiered>",
            "Partial": "<year>202x</year><premiered>2020-03-12</premiered>",
            "Zero": "<year>0000</year><premiered>2020-03-12</premiered>",
            "DateOnly": "<premiered>2020-03-12</premiered>",
            "ValidYear": "<year>2020</year><premiered>2019-03-12</premiered>",
            "Missing": "",
            "Older": "<year>2019</year>",
            "Newer": "<year>2021</year>",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for title, content in movies.items():
                movie = root / title
                movie.mkdir()
                (movie / f"{title}.mkv").write_bytes(b"fixture")
                (movie / "movie.nfo").write_text(
                    f"<movie><title>{title}</title>{content}</movie>", encoding="utf8"
                )
            self._prepare_incremental_scan(scanner)
            with (
                patch.object(scanner, "_resolve_movie_row"),
                patch.object(MetadataLanguageSettings, "get", return_value=["en"]),
            ):
                scanner._scan_movies("library-1", root, "job-1", lambda: False)

        local = {
            entity: json.loads(payload)
            for entity, payload in db.execute(
                "SELECT provider_id,payload FROM metadata_cache WHERE provider='local'"
            )
        }
        self.assertEqual(len(local), len(movies))
        self.assertEqual(
            db.execute(
                "SELECT COUNT(*) FROM catalog_item_projection WHERE locale='en'"
            ),
            [(len(movies),)],
        )
        catalog = Catalog.__new__(Catalog)
        catalog.db = db
        catalog.require_library = MagicMock(
            return_value={"id": "library-1", "type": "movies"}
        )
        catalog.metadata = lambda _user, entity, _language: {"metadata": local[entity]}
        catalog._state = MagicMock(return_value={})
        catalog._date_values = MagicMock(return_value={})
        catalog._projected_page_rows = MagicMock(return_value=None)
        catalog._seed_hydration_rows = MagicMock()
        catalog._preload_state_relationships = MagicMock()
        catalog._preload_projected_states = MagicMock()
        catalog._preload_projected_metadata = MagicMock()
        catalog._serialize = lambda _user, row, _metadata, **_kw: {
            "id": row[0],
            "name": local[row[0]]["title"],
        }
        matching = {"Malformed", "Partial", "Zero", "DateOnly", "ValidYear"}
        for ready in (False, True):
            for filters, expected in (
                ({"year_from": 2020}, matching | {"Newer"}),
                ({"year_to": 2020}, matching | {"Older"}),
                ({"year_from": 2020, "year_to": 2020}, matching),
            ):
                with (
                    self.subTest(indexed=ready, filters=filters),
                    patch.object(catalog, "_read_model_ready", return_value=ready),
                ):
                    result = catalog.list_items("user", "library-1", "en", **filters)
                    self.assertEqual(
                        {item["name"] for item in result["items"]}, expected
                    )
                    self.assertEqual(result["total"], len(expected))

    def test_incremental_movie_scan_preserves_ids_and_reconciles_files(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "Movie (2020)"
                movie.mkdir()
                video = movie / "Movie.mkv"
                subtitle = movie / "Movie.en.srt"
                video.touch()
                subtitle.touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                scanner._prune_missing_entities("library-1")
                entity_id = db.execute("SELECT id FROM library_entities")[0][0]
                db.execute(
                    "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                    (entity_id, "tmdb", "movie", "123", 1),
                )

                subtitle.unlink()
                new_movie = root / "New Movie"
                new_movie.mkdir()
                (new_movie / "New.mkv").touch()
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                scanner._prune_missing_entities("library-1")

                self.assertEqual(
                    db.execute(
                        "SELECT id FROM library_entities WHERE relative_path='Movie (2020)'"
                    )[0][0],
                    entity_id,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT provider_id FROM entity_provider_ids WHERE entity_id=?",
                        (entity_id,),
                    )[0][0],
                    "123",
                )
                self.assertEqual(
                    db.execute(
                        "SELECT relative_path FROM media_files WHERE entity_id=?",
                        (entity_id,),
                    ),
                    [("Movie (2020)/Movie.mkv",)],
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 2
                )
        finally:
            db.close()

    def test_media_file_quick_fingerprint_reuses_row_and_only_content_changes_probe(
        self,
    ):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "Movie"
                movie.mkdir()
                video = movie / "Movie.mkv"
                video.write_bytes(b"same content")

                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                file_id, first_fingerprint, first_mtime = db.execute(
                    "SELECT id,quick_fingerprint,modified_ns FROM media_files"
                )[0]
                db.execute(
                    "CREATE TABLE media_sources(media_file_id TEXT,probe_payload TEXT,"
                    "probed_at TEXT,container,duration_seconds,bitrate,width,height,video_codec,audio_codec)"
                )
                db.execute(
                    "INSERT INTO media_sources(media_file_id,probe_payload,probed_at) VALUES(?,?,?)",
                    (file_id, "old tracks", "old time"),
                )
                first_entity_updated_at = db.execute(
                    "SELECT updated_at FROM library_entities"
                )[0][0]

                with (
                    patch("app.playback.PlaybackManager") as playback,
                    patch(
                        "app.library._quick_fingerprint", wraps=_quick_fingerprint
                    ) as fingerprint,
                ):
                    self._prepare_incremental_scan(scanner)
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)
                    fingerprint.assert_not_called()

                    os.utime(
                        video,
                        ns=(first_mtime + 2_000_000_000, first_mtime + 2_000_000_000),
                    )
                    self._prepare_incremental_scan(scanner)
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)
                    self.assertEqual(fingerprint.call_count, 1)
                    self.assertEqual(
                        db.execute("SELECT id,quick_fingerprint FROM media_files")[0],
                        (file_id, first_fingerprint),
                    )
                    self.assertEqual(
                        db.execute("SELECT updated_at FROM library_entities")[0][0],
                        first_entity_updated_at,
                    )
                    playback.return_value.probe_entity.assert_not_called()

                    self.assertEqual(
                        db.execute("SELECT probe_payload FROM media_sources"),
                        [("old tracks",)],
                    )
                    video.write_bytes(b"changed content")
                    self._prepare_incremental_scan(scanner)
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)
                    self.assertEqual(fingerprint.call_count, 2)
                    self.assertEqual(
                        db.execute("SELECT id FROM media_files")[0][0], file_id
                    )
                    playback.return_value.probe_entity.assert_called_once()
                    self.assertEqual(
                        db.execute(
                            "SELECT media_file_id,probe_payload,probed_at FROM media_sources"
                        ),
                        [(file_id, "{}", "")],
                    )
        finally:
            db.close()

    def test_quick_fingerprint_samples_only_file_edges(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.bin"
            sample = QUICK_FINGERPRINT_SAMPLE_SIZE
            path.write_bytes(b"a" * sample + b"middle" * sample + b"b" * sample)
            fingerprint, bytes_read = _quick_fingerprint(path)
            self.assertEqual(bytes_read, sample * 2)

            data = bytearray(path.read_bytes())
            data[sample + 10] = ord("c")
            path.write_bytes(data)
            middle_fingerprint, middle_bytes_read = _quick_fingerprint(path)
            self.assertEqual(middle_bytes_read, sample * 2)
            self.assertEqual(middle_fingerprint, fingerprint)

            data[10] = ord("z")
            path.write_bytes(data)
            first_fingerprint, _ = _quick_fingerprint(path)
            self.assertNotEqual(first_fingerprint, fingerprint)

            data[-10] = ord("z")
            path.write_bytes(data)
            last_fingerprint, _ = _quick_fingerprint(path)
            self.assertNotEqual(last_fingerprint, first_fingerprint)

    def test_new_audio_inventory_fingerprint_does_not_depend_on_file_contents(self):
        first = _audio_inventory_fingerprint(123, 456)
        second = _audio_inventory_fingerprint(123, 456)

        self.assertEqual(first, second)
        self.assertNotEqual(first, _audio_inventory_fingerprint(124, 456))
        self.assertNotEqual(first, _audio_inventory_fingerprint(123, 457))

    def test_sidecar_display_titles_preserve_descriptors_and_ignore_flags(self):
        media_paths = ["5 Centimeters per Second/5 Centimeters per Second.mkv"]
        self.assertEqual(
            sidecar_display_title(
                "5 Centimeters per Second/5 Centimeters per Second.AI 音声認識.ja.srt",
                "ja",
                "subtitle",
                media_paths,
            ),
            "AI 音声認識 - Japanese (日本語)",
        )
        self.assertEqual(
            sidecar_display_title(
                "5 Centimeters per Second/5 Centimeters per Second.ja.srt",
                "ja",
                "subtitle",
                media_paths,
            ),
            "Japanese (日本語)",
        )
        self.assertEqual(
            sidecar_display_title(
                "5 Centimeters per Second/5 Centimeters per Second.forced.sdh.cc.hi.ja.srt",
                "ja",
                "subtitle",
                media_paths,
            ),
            "Japanese (日本語)",
        )

        self.assertEqual(
            sidecar_display_title(
                "5 Centimeters per Second/5 Centimeters per Second.AI 生成.zh-TW.srt",
                "zh-TW",
                "subtitle",
                media_paths,
            ),
            "AI 生成 - Chinese (Taiwan)",
        )

    def test_sidecar_display_titles_distinguish_stock_bazarr_variants(self):
        for suffix, title in (
            ("en.forced", "English (Forced)"),
            ("en.hi", "English (SDH)"),
            ("en.sdh", "English (SDH)"),
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(
                    sidecar_display_title(
                        f"Movie.{suffix}.srt", "en", "subtitle", ["Movie.mkv"]
                    ),
                    title,
                )

    def test_sidecar_display_title_does_not_use_unmatched_movie_title_as_descriptor(
        self,
    ):
        self.assertEqual(
            sidecar_display_title(
                "Mr.Robot.en.srt",
                "en",
                "subtitle",
                ["Mr.Robot.mkv"],
            ),
            "English",
        )

    def test_sidecar_scan_is_stat_only_and_retains_inaccessible_existing_rows(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                sidecar = root / "Movie.AI 音声認識.ja.srt"
                sidecar.write_text("subtitle", encoding="utf-8")
                first_mtime = sidecar.stat().st_mtime_ns
                db.execute(
                    "INSERT INTO media_files(id,entity_id,relative_path,role,language,flags,size,modified_ns,quick_fingerprint) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        "sidecar-1",
                        "entity-1",
                        sidecar.name,
                        "subtitle",
                        "ja",
                        None,
                        1,
                        first_mtime,
                        "legacy-fingerprint",
                    ),
                )
                with patch("app.library._quick_fingerprint") as fingerprint:
                    result = scanner._files("entity-1", root, [sidecar])
                    fingerprint.assert_not_called()
                    self.assertEqual(result["updated"], 1)
                    self.assertEqual(
                        db.execute(
                            "SELECT id,size,modified_ns,quick_fingerprint FROM media_files WHERE entity_id='entity-1'"
                        )[0][0],
                        "sidecar-1",
                    )

                    with patch("app.library._bounded_sidecar_stat", return_value=None):
                        scanner._files("entity-1", root, [sidecar])
                    self.assertEqual(
                        db.execute(
                            "SELECT id FROM media_files WHERE entity_id='entity-1'"
                        )[0][0],
                        "sidecar-1",
                    )
        finally:
            db.close()

    def test_targeted_movie_scan_only_visits_affected_root(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ("One", "Two"):
                    folder = root / name
                    folder.mkdir()
                    (folder / f"{name}.mkv").write_bytes(name.encode())

                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 2
                )

                (root / "One" / "One.en.srt").write_text("subtitle")
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False, {"One"})

                self.assertEqual(
                    db.execute(
                        "SELECT progress_total FROM library_jobs WHERE id='job-1'"
                    )[0][0],
                    1,
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 2
                )
        finally:
            db.close()

    def test_renamed_movie_preserves_entity_and_file_identity(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                original = root / "Original"
                original.mkdir()
                video = original / "Movie.mkv"
                video.write_bytes(b"stable identity")
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                old_entity, old_file = db.execute(
                    "SELECT e.id,f.id FROM library_entities e JOIN media_files f ON f.entity_id=e.id"
                )[0]

                renamed = root / "Renamed"
                original.rename(renamed)
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                scanner._reconcile_moved_entities("library-1", root)
                scanner._prune_rejected_entities()
                scanner._prune_missing_entities("library-1", root)

                self.assertEqual(
                    db.execute("SELECT id,relative_path FROM library_entities")[0],
                    (old_entity, "Renamed"),
                )
                self.assertEqual(
                    db.execute("SELECT id,relative_path FROM media_files")[0],
                    (old_file, "Renamed/Movie.mkv"),
                )
        finally:
            db.close()

    def test_witnessed_track_move_keeps_file_source_state_and_digest_binding(self):
        from app.track_move_witness import TrackFile, read_witness

        db, scanner = self._scanner_db()
        self.addCleanup(db.close)
        db.execute("ALTER TABLE media_files ADD COLUMN file_hash TEXT")
        db.execute(
            "CREATE TABLE media_sources(id TEXT,entity_id TEXT,media_file_id TEXT)"
        )
        db.execute(
            "CREATE TABLE user_item_state(user_id TEXT,entity_id TEXT,favorite INTEGER,position_seconds REAL)"
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        old_path = root / "Original/song.mp3"
        old_path.parent.mkdir()
        old_path.write_bytes(b"same audio bytes")
        self._prepare_incremental_scan(scanner)
        old_id = scanner._entity("library-1", None, "track", "Original/song.mp3")

        def add_file(entity_id, file_id, path, *, with_witness=False):
            path_stat = path.stat()
            row = TrackFile(
                entity_id,
                file_id,
                path.relative_to(root).as_posix(),
                path_stat.st_size,
                path_stat.st_mtime_ns,
                None,
            )
            marker = None
            if with_witness:
                digest, _ = read_witness(root, row)
                marker = row.bind_digest(digest)
            fingerprint = _audio_inventory_fingerprint(row.size, row.modified_ns)
            db.execute(
                "INSERT INTO media_files(id,entity_id,relative_path,role,size,modified_ns,quick_fingerprint,file_hash) VALUES(?,?,?,'media',?,?,?,?)",
                (
                    file_id,
                    entity_id,
                    row.relative_path,
                    row.size,
                    row.modified_ns,
                    fingerprint,
                    marker,
                ),
            )
            db.execute(
                "INSERT INTO media_sources VALUES(?,?,?)",
                (file_id + "-source", entity_id, file_id),
            )
            return row, marker

        old_file, old_marker = add_file(old_id, "original", old_path, with_witness=True)
        db.execute("INSERT INTO user_item_state VALUES('account',?,1,10)", (old_id,))
        old_path.parent.rename(root / "Renamed")
        destination = root / "Renamed/song.mp3"
        os.utime(
            destination, ns=(old_file.modified_ns, old_file.modified_ns + 3_000_000_000)
        )
        self._prepare_incremental_scan(scanner)
        new_id = scanner._entity("library-1", None, "track", "Renamed/song.mp3")
        new_file, _ = add_file(new_id, "replacement", destination)
        scanner._reconcile_moved_entities("library-1", root, {"Original", "Renamed"})
        self.assertEqual(
            db.execute("SELECT id,relative_path FROM library_entities"),
            [(old_id, "Renamed/song.mp3")],
        )
        digest = TrackFile(
            old_id,
            old_file.file_id,
            old_file.relative_path,
            old_file.size,
            old_file.modified_ns,
            old_marker,
        ).witness_digest
        self.assertEqual(
            db.execute("SELECT id,relative_path,file_hash FROM media_files"),
            [("original", "Renamed/song.mp3", new_file.bind_digest(digest))],
        )
        self.assertEqual(
            db.execute("SELECT * FROM media_sources"),
            [("original-source", old_id, "original")],
        )
        self.assertEqual(
            db.execute("SELECT * FROM user_item_state"), [("account", old_id, 1, 10.0)]
        )

    def test_movie_root_requires_a_playable_video(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "Empty Movie"
                movie.mkdir()
                (movie / "poster.jpg").touch()
                (movie / "Movie.en.srt").touch()

                self._prepare_incremental_scan(scanner)
                with patch.object(scanner, "_resolve_movie_row") as resolve:
                    count = scanner._scan_movies(
                        "library-1", root, "job-1", lambda: False
                    )

                self.assertEqual(count, 0)
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 0
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM media_files")[0][0], 0
                )
                resolve.assert_not_called()
        finally:
            db.close()

    def test_duplicate_fingerprints_only_reuse_unambiguous_filenames(self):
        def file(file_id, path):
            return _MoveFile(
                file_id, path, "media", None, None, 1, 1, "duplicate", None
            )

        old = [
            file("a", "Old/a.mkv"),
            file("b", "Old/one/b.mkv"),
            file("c", "Old/two/b.mkv"),
        ]
        new = [
            file("other-a", "New/a.mkv"),
            file("other-b", "New/b.mkv"),
            file("renamed", "New/renamed.mkv"),
        ]
        self.assertEqual(_pair_moved_files(old, new), [(old[0], new[0])])

    def test_moved_sources_follow_content_and_not_sidecar_positions(self):
        db, scanner = self._scanner_db()
        try:
            db.execute("ALTER TABLE media_files ADD COLUMN image_blur_hash TEXT")
            db.execute(
                "CREATE TABLE media_sources (id TEXT PRIMARY KEY,entity_id TEXT,media_file_id TEXT REFERENCES media_files(id) ON DELETE CASCADE,width INT)"
            )
            db.execute(
                "CREATE TABLE catalog_artwork_selection (entity_id TEXT, provider TEXT)"
            )
            cases = (
                ("movie", "image"),
                ("episode", "image"),
                ("track", "lyrics"),
            )
            for entity_type, role in cases:
                for add_sidecar in (True, False):
                    with self.subTest(entity_type=entity_type, add_sidecar=add_sidecar):
                        self._prepare_incremental_scan(scanner)
                        old_root = f"Old-{entity_type}-{add_sidecar}"
                        new_root = f"New-{entity_type}-{add_sidecar}"
                        old_id = scanner._entity(
                            "library-1", None, entity_type, old_root
                        )
                        new_id = scanner._entity(
                            "library-1", None, entity_type, new_root
                        )
                        scanner._scan_seen_ids.discard(old_id)

                        def file(entity_id, name, file_role, fingerprint, blur=None):
                            file_id = f"{entity_id}/{name}"
                            db.execute(
                                "INSERT INTO media_files(id,entity_id,relative_path,role,size,modified_ns,quick_fingerprint,image_blur_hash) VALUES(?,?,?,?,?,?,?,?)",
                                (
                                    file_id,
                                    entity_id,
                                    name,
                                    file_role,
                                    32,
                                    1,
                                    fingerprint,
                                    blur,
                                ),
                            )
                            return file_id

                        def source(entity_id, file_id, width):
                            source_id = f"playback-{file_id}"
                            db.execute(
                                "INSERT INTO media_sources VALUES(?,?,?,?)",
                                (source_id, entity_id, file_id, width),
                            )
                            return source_id

                        # A multi-source movie flips filename order while a
                        # separate artwork or lyrics file is added or removed.
                        old_path = f"{old_root}/01.mp4"
                        new_path = f"{new_root}/99.mp4"
                        old_file = file(old_id, old_path, "media", "video-a")
                        old_source = source(old_id, old_file, 128)
                        new_file = file(new_id, new_path, "media", "video-a")
                        source(new_id, new_file, 128)
                        expected_sources = [(old_source, old_file, new_path, 128)]
                        if entity_type == "movie":
                            old_alt = file(
                                old_id, f"{old_root}/02.mp4", "media", "video-b"
                            )
                            new_alt_path = f"{new_root}/00.mp4"
                            new_alt = file(new_id, new_alt_path, "media", "video-b")
                            expected_sources.append(
                                (
                                    source(old_id, old_alt, 192),
                                    old_alt,
                                    new_alt_path,
                                    192,
                                )
                            )
                            source(new_id, new_alt, 192)
                        anchor_id, anchor_root = (
                            (new_id, new_root) if add_sidecar else (old_id, old_root)
                        )
                        side_path = (
                            f"{anchor_root}/poster.jpg"
                            if role == "image"
                            else f"{anchor_root}/01.lrc"
                        )
                        sidecar_id = file(
                            anchor_id,
                            side_path,
                            role,
                            "cover" if role == "image" else None,
                            "blur-hash" if role == "image" else None,
                        )
                        original_nfo = file(
                            old_id, f"{old_root}/nested/info.nfo", "metadata", "old-nfo"
                        )
                        new_nfo = f"{new_root}/nested/info.nfo"
                        file(new_id, new_nfo, "metadata", "edited-nfo")
                        if role == "image" and not add_sidecar:
                            db.execute(
                                "INSERT INTO catalog_artwork_selection VALUES(?,'local')",
                                (old_id,),
                            )
                        scanner._reconcile_moved_entities(
                            "library-1", Path("."), {old_root, new_root}
                        )
                        self.assertEqual(
                            db.execute(
                                "SELECT id FROM library_entities WHERE relative_path=?",
                                (new_root,),
                            ),
                            [(old_id,)],
                        )
                        self.assertEqual(
                            sorted(
                                db.execute(
                                    "SELECT s.id,s.media_file_id,f.relative_path,s.width "
                                    "FROM media_sources s JOIN media_files f ON f.id=s.media_file_id "
                                    "WHERE s.entity_id=?",
                                    (old_id,),
                                )
                            ),
                            sorted(expected_sources),
                        )
                        self.assertEqual(
                            db.execute(
                                "SELECT id,relative_path,image_blur_hash FROM media_files WHERE entity_id=? AND role=?",
                                (old_id, role),
                            ),
                            [
                                (
                                    sidecar_id,
                                    side_path,
                                    "blur-hash" if role == "image" else None,
                                )
                            ]
                            if add_sidecar
                            else [],
                        )
                        self.assertEqual(
                            db.execute(
                                "SELECT id,relative_path,quick_fingerprint FROM media_files WHERE entity_id=? AND role='metadata'",
                                (old_id,),
                            ),
                            [(original_nfo, new_nfo, "edited-nfo")],
                        )
                        self.assertFalse(
                            db.execute(
                                "SELECT 1 FROM media_files WHERE entity_id=? UNION ALL SELECT 1 FROM media_sources WHERE entity_id=?",
                                (new_id, new_id),
                            )
                        )
                        self.assertFalse(
                            db.execute(
                                "SELECT 1 FROM catalog_artwork_selection WHERE entity_id=? AND provider='local'",
                                (old_id,),
                            )
                        )
        finally:
            db.close()

    def test_movie_removed_when_its_directory_no_longer_has_playable_video(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "Movie"
                movie.mkdir()
                video = movie / "Movie.mkv"
                video.touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 1
                )

                video.unlink()
                (movie / "Movie.en.srt").touch()
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)

                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 0
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM media_files")[0][0], 0
                )
        finally:
            db.close()

    def test_targeted_empty_movie_cleanup_keeps_unrelated_movie(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ("One", "Two"):
                    movie = root / name
                    movie.mkdir()
                    (movie / f"{name}.mkv").touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)

                (root / "One" / "One.mkv").unlink()
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False, {"One"})
                self._finish_incremental_scan(scanner, "library-1", root)

                self.assertEqual(
                    db.execute(
                        "SELECT relative_path FROM library_entities ORDER BY relative_path"
                    ),
                    [("Two",)],
                )
        finally:
            db.close()

    def test_empty_targeted_reconcile_never_prunes_full_library(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ("One", "Two"):
                    movie = root / name
                    movie.mkdir()
                    (movie / f"{name}.mkv").touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)

                self._prepare_incremental_scan(scanner)
                scanner._scan_movies(
                    "library-1", root, "job-1", lambda: False, targets=set()
                )
                self._finish_targeted_scan(scanner, "library-1", root, set())

                self.assertEqual(
                    db.execute(
                        "SELECT relative_path FROM library_entities ORDER BY relative_path"
                    ),
                    [("One",), ("Two",)],
                )
        finally:
            db.close()

    def test_targeted_series_reconcile_admits_adds_and_removes_roots(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "Example" / "Season 1"
                other = root / "Other" / "Season 1"
                first.mkdir(parents=True)
                other.mkdir(parents=True)
                episode_one = first / "Example - S01E01.mkv"
                episode_one.touch()
                (other / "Other - S01E01.mkv").touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_series("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)
                example_id, season_id = db.execute(
                    "SELECT s.id, se.id FROM library_entities s JOIN library_entities se ON se.parent_id=s.id WHERE s.relative_path='Example' AND se.relative_path='Example/Season 1'"
                )[0]

                new_episode = root / "Example" / "Season 1" / "Example - S01E02.mkv"
                new_episode.touch()
                self._prepare_incremental_scan(scanner)
                scanner._scan_series(
                    "library-1", root, "job-1", lambda: False, targets={"Example"}
                )
                scanner._reconcile_moved_entities("library-1", root, {"Example"})
                scanner._prune_rejected_entities({"Example"})
                scanner._prune_missing_entities("library-1", root, targets={"Example"})
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM library_entities WHERE relative_path='Example'"
                    )[0][0],
                    example_id,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM library_entities WHERE relative_path='Example/Season 1'"
                    )[0][0],
                    season_id,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE entity_type='episode' AND parent_id=?",
                        (season_id,),
                    )[0][0],
                    2,
                )

                episode_one.unlink()
                self._prepare_incremental_scan(scanner)
                scanner._scan_series(
                    "library-1", root, "job-1", lambda: False, targets={"Example"}
                )
                scanner._reconcile_moved_entities("library-1", root, {"Example"})
                scanner._prune_rejected_entities({"Example"})
                scanner._prune_missing_entities("library-1", root, targets={"Example"})
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE entity_type='episode' AND parent_id=?",
                        (season_id,),
                    )[0][0],
                    1,
                )

                new_episode.unlink()
                self._prepare_incremental_scan(scanner)
                scanner._scan_series(
                    "library-1", root, "job-1", lambda: False, targets={"Example"}
                )
                scanner._reconcile_moved_entities("library-1", root, {"Example"})
                scanner._prune_rejected_entities({"Example"})
                scanner._prune_missing_entities("library-1", root, targets={"Example"})
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE relative_path LIKE 'Example%'"
                    )[0][0],
                    0,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE relative_path LIKE 'Other%'"
                    )[0][0],
                    3,
                )
        finally:
            db.close()

    def test_inaccessible_targeted_series_root_is_deferred_and_preserved(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                season = root / "Example" / "Season 1"
                season.mkdir(parents=True)
                episode = season / "Example - S01E01.mkv"
                episode.touch()
                self._prepare_incremental_scan(scanner)
                scanner._scan_series("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)
                before = db.execute(
                    "SELECT entity_type,relative_path FROM library_entities ORDER BY relative_path"
                )
                original_stat = Path.stat

                def inaccessible(path, *args, **kwargs):
                    if path == episode:
                        raise OSError("temporarily unavailable")
                    return original_stat(path, *args, **kwargs)

                with patch.object(Path, "stat", inaccessible):
                    self._prepare_incremental_scan(scanner)
                    scanner._scan_series(
                        "library-1", root, "job-1", lambda: False, targets={"Example"}
                    )
                    scanner._reconcile_moved_entities("library-1", root, {"Example"})
                    scanner._prune_rejected_entities({"Example"})
                    scanner._prune_missing_entities(
                        "library-1", root, targets={"Example"}
                    )
                self.assertEqual(
                    db.execute(
                        "SELECT entity_type,relative_path FROM library_entities ORDER BY relative_path"
                    ),
                    before,
                )
                self.assertIn(_top_level_key("Example"), scanner._scan_deferred_roots)
        finally:
            db.close()

    def test_inaccessible_targeted_root_is_not_treated_as_deleted(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                series = root / "Example"
                season = series / "Season 1"
                season.mkdir(parents=True)
                (season / "Example - S01E01.mkv").touch()
                self._prepare_incremental_scan(scanner)
                scanner._scan_series("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)
                before = db.execute(
                    "SELECT entity_type,relative_path FROM library_entities ORDER BY relative_path"
                )
                original_stat = Path.stat
                original_iterdir = Path.iterdir

                def inaccessible_stat(path, *args, **kwargs):
                    if path == series:
                        raise OSError("temporarily unavailable")
                    return original_stat(path, *args, **kwargs)

                def inaccessible_iterdir(path, *args, **kwargs):
                    if path == series:
                        raise OSError("temporarily unavailable")
                    return original_iterdir(path, *args, **kwargs)

                with (
                    patch.object(Path, "stat", inaccessible_stat),
                    patch.object(Path, "iterdir", inaccessible_iterdir),
                ):
                    self._prepare_incremental_scan(scanner)
                    scanner._scan_series(
                        "library-1", root, "job-1", lambda: False, targets={"Example"}
                    )
                    self._finish_targeted_scan(scanner, "library-1", root, {"Example"})

                self.assertEqual(
                    db.execute(
                        "SELECT entity_type,relative_path FROM library_entities ORDER BY relative_path"
                    ),
                    before,
                )
                self.assertIn(_top_level_key("Example"), scanner._scan_deferred_roots)
        finally:
            db.close()

    def test_targeted_movie_reconcile_admits_and_removes_media(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                existing = root / "Existing"
                existing.mkdir()
                (existing / "Existing.mkv").touch()
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)
                existing_id = db.execute(
                    "SELECT id FROM library_entities WHERE relative_path='Existing'"
                )[0][0]

                added = root / "Added"
                added.mkdir()
                added_video = added / "Added.mkv"
                added_video.touch()
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies(
                    "library-1", root, "job-1", lambda: False, {"Added"}
                )
                self._finish_targeted_scan(scanner, "library-1", root, {"Added"})
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE relative_path='Added'"
                    )[0][0],
                    1,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM library_entities WHERE relative_path='Existing'"
                    )[0][0],
                    existing_id,
                )

                added_video.unlink()
                self._prepare_incremental_scan(scanner)
                scanner._scan_movies(
                    "library-1", root, "job-1", lambda: False, {"Added"}
                )
                self._finish_targeted_scan(scanner, "library-1", root, {"Added"})
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE relative_path='Added'"
                    )[0][0],
                    0,
                )
        finally:
            db.close()

    def test_removing_episode_cleans_its_metadata_but_keeps_shared_show_metadata(self):
        db, scanner = self._scanner_db()
        try:
            db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path) VALUES('show','library-1','series','Show')"
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,parent_id,entity_type,relative_path) VALUES('episode','library-1','show','episode','Show/Episode')"
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path) VALUES('other','library-1','series','Other')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                ("show", "tvdb", "series", "show-id", 1),
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                ("episode", "tvdb", "episode", "episode-id", 1),
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                ("other", "tvdb", "series", "show-id", 1),
            )
            for provider_id in ("show-id", "episode-id"):
                db.execute(
                    "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
                    (
                        "tvdb",
                        "series" if provider_id == "show-id" else "episode",
                        provider_id,
                        "en",
                        "{}",
                        "now",
                        "later",
                    ),
                )
            db.execute("INSERT INTO metadata_hydration_requests VALUES('episode','en')")

            cleanup_entities(db, ["episode"])

            self.assertEqual(
                db.execute("SELECT id FROM library_entities WHERE id='episode'"), []
            )
            self.assertEqual(
                db.execute("SELECT entity_id FROM metadata_hydration_requests"), []
            )
            self.assertEqual(
                db.execute(
                    "SELECT provider_id FROM metadata_cache ORDER BY provider_id"
                ),
                [("show-id",)],
            )
            self.assertEqual(
                db.execute(
                    "SELECT provider_id FROM entity_provider_ids ORDER BY provider_id"
                ),
                [("show-id",), ("show-id",)],
            )
        finally:
            db.close()

    def test_deleting_library_removes_entities_jobs_and_unreferenced_metadata(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        try:
            db.execute("CREATE TABLE libraries (id TEXT PRIMARY KEY)")
            db.execute(
                "CREATE TABLE library_sources (library_id TEXT, source_library_id TEXT)"
            )
            db.execute(
                "CREATE TABLE library_jobs (id TEXT PRIMARY KEY, library_id TEXT)"
            )
            db.execute(
                "CREATE TABLE library_entities (id TEXT PRIMARY KEY, library_id TEXT, parent_id TEXT, entity_type TEXT)"
            )
            db.execute(
                "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT)"
            )
            db.execute("CREATE TABLE media_files (id TEXT, entity_id TEXT)")
            db.execute(
                "CREATE TABLE collection_members (collection_entity_id TEXT, source_entity_id TEXT, position INTEGER)"
            )
            db.execute(
                "CREATE TABLE metadata_hydration_requests (entity_id TEXT, locale TEXT)"
            )
            db.execute(
                "CREATE TABLE metadata_cache (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT)"
            )
            db.execute(
                "CREATE TABLE metadata_images (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, image_type TEXT, image_url TEXT, local_path TEXT)"
            )
            db.execute("INSERT INTO libraries VALUES('library-1')")
            db.execute(
                "INSERT INTO library_entities VALUES('show','library-1',NULL,'series')"
            )
            db.execute(
                "INSERT INTO library_entities VALUES('episode','library-1','show','episode')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES('show','tvdb','series','show-id')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES('episode','tvdb','episode','episode-id')"
            )
            db.execute("INSERT INTO media_files VALUES('file','episode')")
            db.execute("INSERT INTO metadata_hydration_requests VALUES('episode','en')")
            db.execute(
                "INSERT INTO metadata_cache VALUES('tvdb','series','show-id','en','{}','now','later')"
            )
            db.execute(
                "INSERT INTO metadata_cache VALUES('tvdb','series','show-id','ja','{}','now','later')"
            )
            db.execute(
                "INSERT INTO metadata_cache VALUES('tvdb','episode','episode-id','en','{}','now','later')"
            )
            db.execute(
                "INSERT INTO metadata_cache VALUES('tvdb','episode','episode-id','ja','{}','now','later')"
            )
            db.execute(
                "INSERT INTO metadata_cache VALUES('tvdb','movie','old-orphan','ja','{}','now','later')"
            )
            db.execute("INSERT INTO library_jobs VALUES('job','library-1')")

            self.assertTrue(cleanup_library(db, "library-1"))
            for table in (
                "libraries",
                "library_entities",
                "entity_provider_ids",
                "media_files",
                "metadata_hydration_requests",
                "metadata_cache",
                "library_jobs",
            ):
                self.assertEqual(
                    db.execute(f"SELECT COUNT(*) FROM {table}")[0][0], 0, table
                )
        finally:
            db.close()

    def test_library_cleanup_rolls_back_when_final_library_delete_fails(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        try:
            db.execute("CREATE TABLE libraries (id TEXT PRIMARY KEY)")
            db.execute(
                "CREATE TABLE library_sources (library_id TEXT, source_library_id TEXT)"
            )
            db.execute("CREATE TABLE library_jobs (id TEXT, library_id TEXT)")
            db.execute(
                "CREATE TABLE library_entities (id TEXT PRIMARY KEY, library_id TEXT, parent_id TEXT, entity_type TEXT)"
            )
            db.execute(
                "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT)"
            )
            db.execute("CREATE TABLE media_files (id TEXT, entity_id TEXT)")
            db.execute(
                "CREATE TABLE metadata_cache (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT)"
            )
            db.execute(
                "CREATE TRIGGER refuse_library_delete BEFORE DELETE ON libraries BEGIN SELECT RAISE(ABORT, 'delete blocked'); END"
            )
            db.execute("INSERT INTO libraries VALUES('library-1')")
            db.execute(
                "INSERT INTO library_entities VALUES('movie','library-1',NULL,'movie')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES('movie','tmdb','movie','movie-id')"
            )
            db.execute("INSERT INTO media_files VALUES('file','movie')")

            with self.assertRaises(Exception):
                cleanup_library(db, "library-1")

            self.assertEqual(db.execute("SELECT COUNT(*) FROM libraries")[0][0], 1)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 1
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM entity_provider_ids")[0][0], 1
            )
            self.assertEqual(db.execute("SELECT COUNT(*) FROM media_files")[0][0], 1)
        finally:
            db.close()

    def test_library_delete_endpoint_does_not_continue_after_cleanup_failure(self):
        async def invoke():
            with (
                patch.object(library_routes, "require_admin"),
                patch.object(
                    library_routes.store,
                    "delete",
                    side_effect=RuntimeError("cleanup failed"),
                ),
                patch.object(
                    library_routes.scheduler, "remove_library_definition"
                ) as remove,
            ):
                with self.assertRaises(RuntimeError):
                    await library_routes.delete_library("library-1", "admin", "token")
                remove.assert_not_called()

        asyncio.run(invoke())

    def test_deleting_last_entity_removes_cached_image_file(self):
        with tempfile.TemporaryDirectory() as directory:
            db = DatabaseHandler("sqlite", {}, str(Path(directory) / "orchestrator.db"))
            try:
                for sql in (
                    "CREATE TABLE library_entities(id TEXT PRIMARY KEY, library_id TEXT, parent_id TEXT, entity_type TEXT)",
                    "CREATE TABLE entity_provider_ids(entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT)",
                    "CREATE TABLE media_files(id TEXT, entity_id TEXT)",
                    "CREATE TABLE collection_members(collection_entity_id TEXT, source_entity_id TEXT, position INTEGER)",
                    "CREATE TABLE metadata_hydration_requests(entity_id TEXT, locale TEXT)",
                    "CREATE TABLE metadata_cache(provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT)",
                    "CREATE TABLE metadata_images(provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, image_type TEXT, image_url TEXT, local_path TEXT)",
                ):
                    db.execute(sql)
                image_dir = Path(directory) / "metadata-cache" / "images"
                image_dir.mkdir(parents=True)
                image_path = image_dir / "cached.jpg"
                image_path.touch()
                db.execute(
                    "INSERT INTO library_entities VALUES('movie','library-1',NULL,'movie')"
                )
                db.execute(
                    "INSERT INTO entity_provider_ids VALUES('movie','tmdb','movie','movie-id')"
                )
                db.execute(
                    "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?)",
                    (
                        "tmdb",
                        "movie",
                        "movie-id",
                        "en",
                        "Primary",
                        "https://image",
                        str(image_path),
                    ),
                )

                cleanup_entities(db, ["movie"])

                self.assertFalse(image_path.exists())
            finally:
                db.close()

    def test_enumerated_file_stat_is_reused_during_reconciliation(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                video = root / "Movie.mkv"
                video.write_bytes(b"video")
                entries = list(scanner._walk_file_entries(root))

                with (
                    patch.object(
                        Path,
                        "stat",
                        side_effect=AssertionError("unexpected second stat"),
                    ),
                    patch("app.playback.PlaybackManager.probe_entity"),
                ):
                    result = scanner._files("entity-1", root, entries)

                self.assertEqual(result["added"], 1)
        finally:
            db.close()

    def test_sidecar_stat_timeout_includes_waiting_for_shared_worker(self):
        worker = _SidecarStatWorker()
        worker._lock.acquire()
        started = time.monotonic()
        try:
            self.assertIsNone(worker.stat(Path("blocked.srt"), timeout=0.05))
        finally:
            worker._lock.release()
        self.assertLess(time.monotonic() - started, 0.25)

    def test_deleting_large_library_batches_sqlite_variables(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        try:
            db.execute("CREATE TABLE libraries (id TEXT PRIMARY KEY)")
            db.execute(
                "CREATE TABLE library_sources (library_id TEXT, source_library_id TEXT)"
            )
            db.execute("CREATE TABLE library_jobs (id TEXT, library_id TEXT)")
            db.execute(
                "CREATE TABLE library_entities (id TEXT PRIMARY KEY, library_id TEXT, parent_id TEXT, entity_type TEXT)"
            )
            db.execute(
                "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT)"
            )
            db.execute("CREATE TABLE media_files (id TEXT, entity_id TEXT)")
            db.execute(
                "CREATE TABLE collection_members (collection_entity_id TEXT, source_entity_id TEXT, position INTEGER)"
            )
            db.execute(
                "CREATE TABLE metadata_hydration_requests (entity_id TEXT, locale TEXT)"
            )
            db.execute(
                "CREATE TABLE metadata_cache (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT)"
            )
            db.execute(
                "CREATE TABLE metadata_images (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, image_type TEXT, image_url TEXT, local_path TEXT)"
            )
            db.execute("INSERT INTO libraries VALUES('large-library')")
            for index in range(1100):
                entity_id = f"entity-{index}"
                db.execute(
                    "INSERT INTO library_entities VALUES(?,?,NULL,'movie')",
                    (entity_id, "large-library"),
                )
                db.execute(
                    "INSERT INTO entity_provider_ids VALUES(?,?,?,?)",
                    (entity_id, "tmdb", "movie", entity_id),
                )
                db.execute(
                    "INSERT INTO media_files VALUES(?,?)", (f"file-{index}", entity_id)
                )
                db.execute(
                    "INSERT INTO metadata_hydration_requests VALUES(?,?)",
                    (entity_id, "en"),
                )

            self.assertTrue(cleanup_library(db, "large-library"))
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 0
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM entity_provider_ids")[0][0], 0
            )
            self.assertEqual(db.execute("SELECT COUNT(*) FROM media_files")[0][0], 0)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM metadata_hydration_requests")[0][0], 0
            )
        finally:
            db.close()

    def test_orphan_cleanup_removes_leftovers_when_no_libraries_remain(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        try:
            db.execute("CREATE TABLE libraries (id TEXT PRIMARY KEY)")
            db.execute(
                "CREATE TABLE library_entities (id TEXT PRIMARY KEY, library_id TEXT, parent_id TEXT, entity_type TEXT)"
            )
            db.execute(
                "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT)"
            )
            db.execute("CREATE TABLE media_files (id TEXT, entity_id TEXT)")
            db.execute(
                "CREATE TABLE collection_members (collection_entity_id TEXT, source_entity_id TEXT, position INTEGER)"
            )
            db.execute(
                "CREATE TABLE metadata_hydration_requests (entity_id TEXT, locale TEXT)"
            )
            db.execute(
                "CREATE TABLE metadata_cache (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT)"
            )
            db.execute(
                "CREATE TABLE metadata_images (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, image_type TEXT, image_url TEXT, local_path TEXT)"
            )
            db.execute(
                "INSERT INTO library_entities VALUES('old','deleted-library',NULL,'movie')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES('old','tmdb','movie','old-movie')"
            )
            db.execute("INSERT INTO media_files VALUES('old-file','old')")
            db.execute("INSERT INTO metadata_hydration_requests VALUES('old','ja')")
            db.execute(
                "INSERT INTO metadata_cache VALUES('tmdb','movie','old-movie','ja','{}','now','later')"
            )
            db.execute(
                "INSERT INTO metadata_cache VALUES('tmdb','movie','orphan','en','{}','now','later')"
            )

            cleanup_orphans(db)

            for table in (
                "library_entities",
                "entity_provider_ids",
                "media_files",
                "metadata_hydration_requests",
                "metadata_cache",
                "metadata_images",
            ):
                self.assertEqual(
                    db.execute(f"SELECT COUNT(*) FROM {table}")[0][0], 0, table
                )
        finally:
            db.close()

    def test_incremental_series_scan_preserves_hierarchy_and_removes_missing_episode(
        self,
    ):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                season = root / "Example" / "Season 1"
                season.mkdir(parents=True)
                first = season / "Example - S01E01.mkv"
                first.touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_series("library-1", root, "job-1", lambda: False)
                scanner._prune_missing_entities("library-1")
                original = {
                    row[1]: row[0]
                    for row in db.execute(
                        "SELECT id,relative_path FROM library_entities"
                    )
                }

                second = season / "Example - S01E02.mkv"
                second.touch()
                self._prepare_incremental_scan(scanner)
                scanner._scan_series("library-1", root, "job-1", lambda: False)
                scanner._prune_missing_entities("library-1")
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM library_entities WHERE relative_path='Example'"
                    )[0][0],
                    original["Example"],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM library_entities WHERE relative_path='Example/Season 1'"
                    )[0][0],
                    original["Example/Season 1"],
                )

                first.unlink()
                self._prepare_incremental_scan(scanner)
                scanner._scan_series("library-1", root, "job-1", lambda: False)
                scanner._prune_missing_entities("library-1")
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE entity_type='episode'"
                    )[0][0],
                    1,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT relative_path FROM library_entities WHERE entity_type='episode'"
                    ),
                    [("Example/Season 1/Example - S01E02.mkv",)],
                )
        finally:
            db.close()

    def test_series_scan_publishes_each_admitted_series_in_order(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ("Alpha", "Beta"):
                    season = root / name / "Season 1"
                    season.mkdir(parents=True)
                    (season / f"{name} - S01E01.mkv").touch()
                self._prepare_incremental_scan(scanner)
                scanner._publish_root = MagicMock()

                scanner._scan_series("library-1", root, "job-1", lambda: False)

                published_paths = [
                    db.execute(
                        "SELECT relative_path FROM library_entities WHERE id=?",
                        (call.args[0],),
                    )[0][0]
                    for call in scanner._publish_root.call_args_list
                ]
                self.assertEqual(published_paths, ["Alpha", "Beta"])
        finally:
            db.close()

    def test_tv_scan_admits_only_series_and_seasons_with_playable_episodes(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first_season = root / "Example" / "Season 1"
                empty_season = root / "Example" / "Season 2"
                empty_series = root / "Empty" / "Season 1"
                unmapped_series = root / "Unmapped"
                for path in (first_season, empty_season, empty_series, unmapped_series):
                    path.mkdir(parents=True)
                episode = first_season / "Example - S01E01.mkv"
                episode.touch()
                (first_season / "Example - S01E01.en.srt").touch()
                (empty_season / "poster.jpg").touch()
                (empty_series / "poster.jpg").touch()
                (unmapped_series / "feature.mkv").touch()

                self._prepare_incremental_scan(scanner)
                count = scanner._scan_series("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)

                self.assertEqual(count, 1)
                self.assertEqual(
                    db.execute(
                        "SELECT entity_type,relative_path FROM library_entities ORDER BY length(relative_path),relative_path"
                    ),
                    [
                        ("series", "Example"),
                        ("season", "Example/Season 1"),
                        ("episode", "Example/Season 1/Example - S01E01.mkv"),
                    ],
                )
                self.assertEqual(
                    db.execute("SELECT role FROM media_files ORDER BY role"),
                    [("media",), ("subtitle",)],
                )
        finally:
            db.close()

    def test_series_removed_when_last_playable_episode_disappears(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                season = root / "Example" / "Season 1"
                season.mkdir(parents=True)
                episode = season / "Example - S01E01.mkv"
                episode.touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_series("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 3
                )

                episode.unlink()
                self._prepare_incremental_scan(scanner)
                scanner._scan_series("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)

                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 0
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM media_files")[0][0], 0
                )
        finally:
            db.close()

    def test_movie_scan_failure_does_not_prune_existing_entity(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "Movie"
                movie.mkdir()
                (movie / "Movie.mkv").touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_movies("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)
                entity_id = db.execute("SELECT id FROM library_entities")[0][0]

                self._prepare_incremental_scan(scanner)
                with patch.object(
                    scanner,
                    "_walk_file_entries",
                    side_effect=PermissionError("denied"),
                ):
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)

                self.assertTrue(scanner._scan_complete)
                self.assertEqual(
                    db.execute("SELECT id FROM library_entities"), [(entity_id,)]
                )
                self.assertTrue(scanner._scan_deferred_roots)
        finally:
            db.close()

    def test_movie_disappearing_after_preflight_leaves_no_provisional_entity(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "Movie"
                movie.mkdir()
                video = movie / "Movie.mkv"
                video.touch()
                original_files = scanner._files

                def remove_before_reconcile(*args, **kwargs):
                    video.unlink()
                    return original_files(*args, **kwargs)

                self._prepare_incremental_scan(scanner)
                with patch.object(
                    scanner, "_files", side_effect=remove_before_reconcile
                ):
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)
                self._finish_incremental_scan(scanner, "library-1", root)

                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM library_entities")[0][0], 0
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM media_files")[0][0], 0
                )
        finally:
            db.close()

    def test_series_root_resolution_does_not_seed_children_before_inventory(self):
        db, scanner = self._scanner_db()
        try:
            db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path) VALUES('series-1','library-1','series','Example [tvdbid-12345]')"
            )
            scanner._scan_seen_ids = {"series-1"}
            scanner._scan_created_ids = ["series-1"]
            service = MagicMock()
            with (
                patch.object(scanner, "_aggregate_series_children") as aggregate,
                patch.object(scanner, "_derive_tvdb_episode_ids") as derive,
                patch.object(scanner, "_seed_all_children") as seed,
                patch.object(scanner, "_fetch_configured_locales"),
            ):
                service.resolve_inventory_entity.return_value = {
                    "providerIds": [{"provider": "tvdb", "id": "12345"}],
                    "metadata": {"children": []},
                }
                scanner._resolve_series_root(
                    "library-1",
                    "series-1",
                    "Example [tvdbid-12345]",
                    service,
                    "job-1",
                    lambda: False,
                )

            aggregate.assert_not_called()
            derive.assert_not_called()
            seed.assert_not_called()
        finally:
            db.close()

    def test_series_scan_child_query_binds_series_parent_twice(self):
        db, scanner = self._scanner_db()
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS metadata_cache (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT, PRIMARY KEY(provider, entity_type, provider_id, locale))"
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,parent_id,entity_type,relative_path) VALUES(?,?,?,?,?)",
                ("series-1", "library-1", None, "series", "Example"),
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,parent_id,entity_type,relative_path) VALUES(?,?,?,?,?)",
                ("season-1", "library-1", "series-1", "season", "Example/Season 1"),
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,parent_id,entity_type,relative_path) VALUES(?,?,?,?,?)",
                (
                    "episode-1",
                    "library-1",
                    "season-1",
                    "episode",
                    "Example/Season 1/Episode 1",
                ),
            )
            children = scanner.db.execute(
                "SELECT id FROM library_entities WHERE library_id=? AND (parent_id=? OR parent_id IN (SELECT id FROM library_entities WHERE parent_id=? AND entity_type='season'))",
                ("library-1", "series-1", "series-1"),
            )
            self.assertEqual({row[0] for row in children}, {"season-1", "episode-1"})
        finally:
            db.close()

    def test_incremental_music_scan_removes_stale_track_without_resetting_release(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                album = root / "Artist" / "Album"
                album.mkdir(parents=True)
                first = album / "01 - First.mp3"
                second = album / "02 - Second.mp3"
                first.touch()
                second.touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_music("library-1", root, "job-1", lambda: False)
                scanner._prune_missing_entities("library-1")
                release_id = db.execute(
                    "SELECT id FROM library_entities WHERE entity_type='release'"
                )[0][0]

                second.unlink()
                self._prepare_incremental_scan(scanner)
                scanner._scan_music("library-1", root, "job-1", lambda: False)
                scanner._prune_missing_entities("library-1")
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM library_entities WHERE entity_type='release'"
                    )[0][0],
                    release_id,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE entity_type='track'"
                    )[0][0],
                    1,
                )
        finally:
            db.close()

    def test_music_filename_fallback_removes_numeric_track_prefixes(self):
        self.assertEqual(
            _music_filename_parts(Path("01. Track name.flac")),
            ("Track name", None, 1),
        )
        self.assertEqual(
            _music_filename_parts(Path("2.03. Track name.flac")),
            ("Track name", 2, 3),
        )
        self.assertEqual(
            _music_filename_parts(Path("Track name.flac")),
            ("Track name", None, None),
        )
        self.assertEqual(
            _inventory_query("Artist/2.03. Track name.flac")[0],
            "Track name",
        )
        self.assertEqual(
            _music_local_document(
                Path("1.01. Tagged title.flac"),
                {"TITLE": "1.01. Tagged title"},
                "track",
            )["title"],
            "Tagged title",
        )

    def test_music_local_metadata_keeps_track_artists_and_common_tag_aliases(self):
        self.assertEqual(_audio_tag_key("PERFORMER"), "ARTIST")
        self.assertEqual(_audio_tag_key("ARTISTS"), "ARTIST")
        document = _music_local_document(
            Path("1.01. Track.flac"),
            {"ARTIST": "Track Artist;Featured Artist", "ALBUMARTIST": "Album Artist"},
            "track",
            artist_name="Album Artist",
        )
        self.assertEqual(
            document["artists"],
            [{"name": "Track Artist"}, {"name": "Featured Artist"}],
        )
        self.assertEqual(document["contributingArtists"], document["artists"])

        fallback = _music_local_document(
            Path("1.02. Track.flac"),
            {},
            "track",
            artist_name="Album Artist",
        )
        self.assertEqual(fallback["artists"], [{"name": "Album Artist"}])

    def test_audio_parser_prefers_structured_artists_over_joined_aliases(self):
        audio = MagicMock()
        audio.tags = {
            "artist": ["Aiobahn feat. ヰ世界情緒"],
            "artists": ["Aiobahn", "ヰ世界情緒"],
            "albumartist": ["Aiobahn feat. ヰ世界情緒"],
            "musicbrainz_artistid": ["mb-aiobahn", "mb-uisekai"],
            "musicbrainz_albumartistid": ["mb-aiobahn", "mb-uisekai"],
        }
        audio.info = MagicMock(length=None)

        with patch("mutagen.File", return_value=audio):
            tags = parse_audio_tags(Path("new-world.flac"))

        self.assertEqual(tags["ARTIST"], "Aiobahn;ヰ世界情緒")
        self.assertEqual(
            _music_primary_artist_credit(tags),
            {"name": "Aiobahn", "id": "mb-aiobahn"},
        )
        document = _music_local_document(Path("1.01. new world.flac"), tags, "release")
        self.assertEqual(document["albumArtist"], "Aiobahn")
        self.assertEqual(
            document["artists"],
            [
                {"name": "Aiobahn", "id": "mb-aiobahn"},
                {"name": "ヰ世界情緒", "id": "mb-uisekai"},
            ],
        )

    def test_music_primary_artist_credit_uses_ordered_structured_names(self):
        for album, join_phrase in (("CALL", "×"), ("生存", "×")):
            with self.subTest(album=album):
                tags = {
                    "ARTIST": "ヰ世界情緒;春猿火",
                    "ALBUMARTIST": f"ヰ世界情緒{join_phrase}春猿火",
                    "MUSICBRAINZ_ARTISTID": "mb-uisekai;mb-harusaruhi",
                    "MUSICBRAINZ_ALBUMARTISTID": "mb-uisekai;mb-harusaruhi",
                }

                self.assertEqual(
                    _music_primary_artist_credit(tags),
                    {"name": "ヰ世界情緒", "id": "mb-uisekai"},
                )
                document = _music_local_document(Path(f"{album}.flac"), tags, "release")
                self.assertEqual(document["albumArtist"], "ヰ世界情緒")
                self.assertEqual(
                    [credit["name"] for credit in document["artists"]],
                    ["ヰ世界情緒", "春猿火"],
                )

    def test_music_primary_artist_ignores_joined_album_scalar_when_structured(self):
        tags = {
            "ARTIST": "Aiobahn;ヰ世界情緒",
            "ALBUMARTIST": "Aiobahn feat. ヰ世界情緒",
            "MUSICBRAINZ_ARTISTID": "mb-aiobahn;mb-uisekai",
            "MUSICBRAINZ_ALBUMARTISTID": "mb-aiobahn",
        }

        self.assertEqual(
            _music_primary_artist_credit(tags),
            {"name": "Aiobahn", "id": "mb-aiobahn"},
        )

    def test_music_primary_artist_uses_ordered_plural_album_artist_names(self):
        tags = {
            "ARTIST": "Aiobahn feat. ヰ世界情緒",
            "ALBUMARTIST": "Aiobahn;ヰ世界情緒",
            "MUSICBRAINZ_ARTISTID": "mb-aiobahn;mb-uisekai",
            "MUSICBRAINZ_ALBUMARTISTID": "mb-aiobahn;mb-uisekai",
        }

        self.assertEqual(
            _music_primary_artist_credit(tags),
            {"name": "Aiobahn", "id": "mb-aiobahn"},
        )

    def test_music_rescan_refreshes_parent_for_existing_release_identity(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                album = root / "Aiobahn feat. ヰ世界情緒" / "new world"
                album.mkdir(parents=True)
                track = album / "01. new world.flac"
                track.touch()
                tags = {
                    "TITLE": "new world",
                    "ALBUM": "new world",
                    "ALBUMARTIST": "Aiobahn feat. ヰ世界情緒",
                    "ARTIST": "Aiobahn;ヰ世界情緒",
                    "MUSICBRAINZ_ARTISTID": "mb-aiobahn;mb-uisekai",
                    "MUSICBRAINZ_ALBUMARTISTID": "mb-aiobahn;mb-uisekai",
                    "MUSICBRAINZ_ALBUMID": "mb-new-world",
                    "TRACKNUMBER": "1",
                }

                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags", return_value=tags),
                    patch.object(scanner, "_resolve_music_group"),
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)

                (artist_id,) = db.execute(
                    "SELECT id FROM library_entities WHERE entity_type='artist' AND relative_path='Aiobahn'"
                )[0]
                (release_id,) = db.execute(
                    "SELECT id FROM library_entities WHERE entity_type='release'"
                )[0]
                participant_id = scanner._entity(
                    "library-1", None, "artist", "ヰ世界情緒"
                )
                db.execute(
                    "UPDATE library_entities SET parent_id=? WHERE id=?",
                    (participant_id, release_id),
                )

                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags", return_value=tags),
                    patch.object(scanner, "_resolve_music_group"),
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)

                self.assertEqual(
                    db.execute(
                        "SELECT parent_id FROM library_entities WHERE id=?",
                        (release_id,),
                    ),
                    [(artist_id,)],
                )
        finally:
            db.close()

    def test_same_name_artist_folders_keep_distinct_release_owners_on_rescan(self):
        for provider_order in (("mb-one", "mb-two"), ("mb-two", "mb-one")):
            with (
                self.subTest(order=provider_order),
                tempfile.TemporaryDirectory() as directory,
            ):
                db, scanner = self._scanner_db()
                try:
                    root = Path(directory)
                    tags_by_path = {}
                    for folder, mbid in zip(
                        ("First physical artist", "Second physical artist"),
                        provider_order,
                        strict=True,
                    ):
                        album = root / folder / "Same Album"
                        album.mkdir(parents=True)
                        track = album / "01. Track.flac"
                        track.touch()
                        (album.parent / "folder.jpg").write_bytes(mbid.encode())
                        if folder.startswith("First"):
                            wrong_id = provider_order[1]
                            (album.parent / "artist.nfo").write_text(
                                f'<artist><name>Same Name</name><uniqueid type="musicbrainz">{wrong_id}</uniqueid></artist>',
                                encoding="utf-8",
                            )
                        tags_by_path[track] = {
                            "TITLE": "Track",
                            "ALBUM": "Same Album",
                            "ALBUMARTIST": "Same Name",
                            "ARTIST": "Same Name",
                            "MUSICBRAINZ_ALBUMARTISTID": mbid,
                            "MUSICBRAINZ_ALBUMID": "release-" + mbid,
                            "TRACKNUMBER": "1",
                        }
                    self._prepare_incremental_scan(scanner)
                    with (
                        patch(
                            "app.library.parse_audio_tags",
                            side_effect=lambda path: tags_by_path[Path(path)],
                        ),
                        patch.object(scanner, "_resolve_music_group"),
                    ):
                        scanner._scan_music("library-1", root, "job-1", lambda: False)
                        first = db.execute(
                            "SELECT r.id,r.parent_id,p.provider_id FROM library_entities r "
                            "JOIN entity_provider_ids p ON p.entity_id=r.parent_id "
                            "AND p.provider='musicbrainz' AND p.identifier_type='artist' "
                            "WHERE r.entity_type='release' ORDER BY r.relative_path"
                        )
                        self.assertEqual(
                            [row[2] for row in first], list(provider_order)
                        )
                        self.assertEqual(len({row[1] for row in first}), 2)
                        self.assertEqual(
                            db.execute(
                                "SELECT p.provider_id,m.relative_path FROM media_files m "
                                "JOIN entity_provider_ids p ON p.entity_id=m.entity_id "
                                "AND p.provider='musicbrainz' AND p.identifier_type='artist' "
                                "WHERE m.role='image' ORDER BY m.relative_path"
                            ),
                            list(
                                zip(
                                    provider_order,
                                    (
                                        "First physical artist/folder.jpg",
                                        "Second physical artist/folder.jpg",
                                    ),
                                    strict=True,
                                )
                            ),
                        )
                        # Temporarily missing artist IDs don't detach existing
                        # albums from their distinct local artist owners.
                        for tags in tags_by_path.values():
                            tags.pop("MUSICBRAINZ_ALBUMARTISTID")
                        self._prepare_incremental_scan(scanner)
                        scanner._scan_music("library-1", root, "job-1", lambda: False)
                        self.assertEqual(
                            db.execute(
                                "SELECT r.id,r.parent_id,p.provider_id FROM library_entities r "
                                "JOIN entity_provider_ids p ON p.entity_id=r.parent_id "
                                "AND p.provider='musicbrainz' AND p.identifier_type='artist' "
                                "WHERE r.entity_type='release' ORDER BY r.relative_path"
                            ),
                            first,
                        )
                finally:
                    db.close()

    def test_music_local_metadata_keeps_album_type_tags(self):
        self.assertEqual(_audio_tag_key("MUSICBRAINZ ALBUM TYPE"), "ALBUMTYPE")
        document = _music_local_document(
            Path("1.01. Track.flac"),
            {
                "ALBUM": "Live EP",
                "ALBUMTYPE": "EP",
                "ALBUMTYPES": "EP;Live",
            },
            "release",
        )

        self.assertEqual(document["albumType"], "EP")
        self.assertEqual(document["albumSecondaryTypes"], ["Live"])

    def test_music_track_documents_prefer_track_artists_over_release_artists(self):
        scanner = LibraryScanner.__new__(LibraryScanner)
        scanner._music_local_metadata = {
            "track-1": {
                "title": "Track",
                "artists": [{"name": "Track Artist"}],
                "contributingArtists": [{"name": "Track Artist"}],
                "trackNumber": 1,
                "discNumber": 1,
            }
        }
        release_documents = {
            "release-1": {
                "providerId": "release-mbid",
                "title": "Album",
                "artists": [{"name": "Album Artist"}],
                "contributingArtists": [{"name": "Album Artist"}],
                "tracks": [
                    {
                        "id": "track-1",
                        "title": "Track",
                        "position": 1,
                        "disc": 1,
                    }
                ],
            }
        }

        values = scanner._music_track_documents(
            "track-1",
            "release-1",
            "track-1",
            release_documents,
            MagicMock(),
            ["en"],
        )

        self.assertEqual(values["en"]["artists"], [{"name": "Track Artist"}])
        self.assertEqual(
            values["en"]["contributingArtists"], [{"name": "Track Artist"}]
        )

    def test_music_track_documents_merge_local_and_provider_artist_credits(self):
        scanner = LibraryScanner.__new__(LibraryScanner)
        scanner._music_local_metadata = {
            "track-1": {
                "title": "new world",
                "artists": [{"name": "Aiobahn feat. ヰ世界情緒"}],
                "trackNumber": 1,
                "discNumber": 1,
            }
        }
        release_documents = {
            "release-1": {
                "en": {
                    "providerId": "release-mbid",
                    "title": "new world",
                    "tracks": [
                        {
                            "id": "track-1",
                            "title": "new world",
                            "position": 1,
                            "disc": 1,
                            "artists": [
                                {
                                    "id": "mb-aiobahn",
                                    "name": "Aiobahn",
                                    "joinPhrase": " feat. ",
                                },
                                {
                                    "id": "mb-uisekai",
                                    "name": "ヰ世界情緒",
                                    "joinPhrase": "",
                                },
                            ],
                        }
                    ],
                }
            }
        }

        values = scanner._music_track_documents(
            "track-1",
            "release-1",
            "track-1",
            release_documents,
            MagicMock(),
            ["en"],
        )

        self.assertEqual(
            values["en"]["artists"],
            [
                {"name": "Aiobahn", "id": "mb-aiobahn", "joinPhrase": " feat. "},
                {"name": "ヰ世界情緒", "id": "mb-uisekai", "joinPhrase": ""},
            ],
        )

    @patch.object(MetadataLanguageSettings, "get", return_value=["en", "fr"])
    def test_flac_title_rescan(self, _languages):
        from base64 import b64decode

        from alembic import command
        from alembic.config import Config
        from app.catalog import Catalog
        from app.catalog_read_model import CatalogReadModel
        from mutagen.flac import FLAC, Picture

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "Music"
        album = root / "Artist" / "Album"
        album.mkdir(parents=True)
        track = album / "01. Filename.flac"
        # 50 ms of mono silence encoded by FFmpeg, with padding removed.
        track.write_bytes(
            b64decode(
                "ZkxhQ4AAACICQAJAAAAAAASVAfQA8AAAAAAAAAAAAAAAAAAAAAAAAAAA//h0CAABjyQAAAB9Xw=="
            )
        )
        audio = FLAC(track)
        audio["album"] = "Album"
        audio["artist"] = "Artist"

        project = Path(__file__).resolve().parents[2]
        database = root.parent / "test.db"
        config = Config(str(project / "alembic.ini"))
        config.set_main_option("script_location", (project / "migrations").as_posix())
        config.set_main_option("sqlalchemy.url", f"sqlite:///{database.as_posix()}")
        command.upgrade(config, "head")
        db = DatabaseHandler("sqlite", {}, str(database))
        self.addCleanup(db.close)
        db.execute("INSERT INTO users(id,username,password) VALUES('u','user','test')")
        db.execute(
            "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
            "VALUES('lib','Music','music',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
            (str(root),),
        )
        db.execute(
            "INSERT INTO user_library_access VALUES('u','lib',CURRENT_TIMESTAMP)"
        )
        db.execute(
            "INSERT INTO library_jobs(id,library_id,kind,created_at) "
            "VALUES('job','lib','scan',CURRENT_TIMESTAMP)"
        )
        catalog = Catalog()
        catalog.db = db
        CatalogReadModel(db).rebuild(["en", "fr"])
        service = MagicMock()
        lookup = service.client.return_value.search_releases
        lookup.side_effect = ProviderError("offline")

        def scan(title):
            audio["title"] = title
            audio.save()
            lookup.reset_mock()
            scanner = LibraryScanner(SimpleNamespace(db=db, update_job=MagicMock()))
            self._prepare_incremental_scan(scanner)
            with (
                patch("app.providers.MetadataService", return_value=service),
                patch("app.playback.PlaybackManager"),
            ):
                scanner._scan_music("lib", root, "job", lambda: False)
            lookup.assert_called_once()
            # Outages must remain retryable. Only definitive misses are cached.
            key = ("musicbrainz", "search-release", *lookup.call_args.args)
            with self.assertRaises(type(lookup.side_effect)):
                scanner._music_provider_cached(key, lambda: lookup(*key[2:]))
            self.assertEqual(
                lookup.call_count,
                1 if isinstance(lookup.side_effect, ProviderNotFoundError) else 2,
            )

        def check_title(expected, missing):
            for locale in ("en", "fr"):
                metadata = catalog.metadata("u", track_id, locale)["metadata"]
                self.assertEqual(metadata["title"], expected)
                result = catalog.search("u", expected, locale, 1, 10, "track")
                self.assertEqual(
                    [(item["id"], item["name"]) for item in result["items"]],
                    [(track_id, expected)],
                )
                self.assertEqual(
                    catalog.search("u", missing, locale, 1, 10, "track")["total"], 0
                )

        scan("Sunflower")
        (track_id,) = db.execute(
            "SELECT id FROM library_entities WHERE entity_type='track'"
        )[0]
        check_title("Sunflower", "Filename")
        db.execute(
            "INSERT INTO user_item_state(user_id,entity_id,favorite,position_seconds,updated_at) "
            "VALUES('u',?,1,42,CURRENT_TIMESTAMP)",
            (track_id,),
        )
        db.execute(
            "INSERT INTO user_playlists(id,user_id,name,created_at,updated_at) "
            "VALUES('p','u','Mix',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.execute(
            "INSERT INTO user_playlist_items(id,playlist_id,entity_id,position,added_at) "
            "VALUES('entry','p',?,0,CURRENT_TIMESTAMP)",
            (track_id,),
        )
        scan("Moonlight")
        check_title("Moonlight", "Sunflower")

        (album / "album.nfo").write_text("<album><title>Release</title></album>")
        picture = Picture()
        picture.type = 3
        picture.mime = "image/png"
        picture.data = b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
            "+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        audio.add_picture(picture)
        scan("Waterfall")
        check_title("Waterfall", "Moonlight")
        lookup.side_effect = ProviderNotFoundError("no match")
        scan("Evergreen")
        check_title("Evergreen", "Waterfall")
        track.with_suffix(".nfo").write_text("<track><title>Sidecar</title></track>")
        scan("Hidden")
        check_title("Sidecar", "Hidden")
        scan("Overridden")
        check_title("Sidecar", "Overridden")
        track.with_suffix(".nfo").unlink()
        scan("Restored")
        check_title("Restored", "Sidecar")
        self.assertEqual(FLAC(track).pictures[0].data, picture.data)
        self.assertEqual(
            db.execute(
                "SELECT entity_id,favorite,position_seconds FROM user_item_state"
            ),
            [(track_id, 1, 42)],
        )
        self.assertEqual(
            db.execute(
                "SELECT playlist_id,entity_id,position FROM user_playlist_items"
            ),
            [("p", track_id, 0)],
        )

    def test_music_scan_uses_filename_numbers_and_title_fallback(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                album = root / "Artist" / "Album"
                album.mkdir(parents=True)
                (album / "1.01. ラケナリアの夢.flac").touch()

                self._prepare_incremental_scan(scanner)
                scanner._scan_music("library-1", root, "job-1", lambda: False)

                (track_id,) = db.execute(
                    "SELECT id FROM library_entities WHERE entity_type='track'"
                )[0]
                self.assertEqual(
                    db.execute(
                        "SELECT disc_number,track_number FROM library_entities WHERE id=?",
                        (track_id,),
                    ),
                    [(1, 1)],
                )
                self.assertEqual(
                    scanner._music_local_metadata[track_id]["title"],
                    "ラケナリアの夢",
                )
                self.assertEqual(
                    scanner._music_local_metadata[track_id]["tracks"][0]["title"],
                    "ラケナリアの夢",
                )
        finally:
            db.close()

    def test_music_scan_resolves_each_album_before_discovering_the_next(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "Artist" / "Album A"
                second = root / "Artist" / "Album B"
                first.mkdir(parents=True)
                second.mkdir(parents=True)
                first_track = first / "01. First.flac"
                second_track = second / "01. Second.flac"
                first_track.touch()
                second_track.touch()
                tags = {
                    first_track: {
                        "TITLE": "First",
                        "ALBUM": "Album A",
                        "ALBUMARTIST": "Artist",
                    },
                    second_track: {
                        "TITLE": "Second",
                        "ALBUM": "Album B",
                        "ALBUMARTIST": "Artist",
                    },
                }
                resolved = []

                def resolve(*args):
                    resolved.append(args[6][0]["local"]["title"])

                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags", side_effect=tags.get),
                    patch.object(scanner, "_resolve_music_group", side_effect=resolve),
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)

                self.assertEqual(resolved, ["First", "Second"])
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE entity_type='release'"
                    )[0][0],
                    2,
                )
        finally:
            db.close()

    def test_music_group_publishes_only_after_its_metadata_phase(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "Artist" / "Album A"
                second = root / "Artist" / "Album B"
                first.mkdir(parents=True)
                second.mkdir(parents=True)
                first_track = first / "01. First.flac"
                second_track = second / "01. Second.flac"
                first_track.touch()
                second_track.touch()
                tags = {
                    first_track: {
                        "TITLE": "First",
                        "ALBUM": "Album A",
                        "ALBUMARTIST": "Artist",
                    },
                    second_track: {
                        "TITLE": "Second",
                        "ALBUM": "Album B",
                        "ALBUMARTIST": "Artist",
                    },
                }
                events = []

                def resolve(*args):
                    events.append(("metadata", args[6][0]["local"]["title"]))

                def publish(*_args):
                    events.append(("publish", None))

                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags", side_effect=tags.get),
                    patch("app.playback.PlaybackManager"),
                    patch.object(scanner, "_resolve_music_group", side_effect=resolve),
                    patch.object(scanner, "_publish_root", side_effect=publish),
                    patch.object(scanner, "_flush_publications"),
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)

                self.assertEqual(
                    events,
                    [
                        ("metadata", "First"),
                        ("publish", None),
                        ("metadata", "Second"),
                        ("publish", None),
                    ],
                )
        finally:
            db.close()

    def test_music_inventory_cache_skips_mutagen_and_provider_on_unchanged_rescan(
        self,
    ):
        db, scanner = self._scanner_db()
        try:
            self._enable_music_inventory(db)
            self._enable_music_identity_keys(db)
            scanner.store.update_job = MagicMock()
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                album = root / "Artist" / "Album"
                album.mkdir(parents=True)
                track = album / "01. Track.flac"
                track.touch()
                tags = {
                    "TITLE": "Track",
                    "ALBUM": "Album",
                    "ALBUMARTIST": "Artist",
                    "TRACKNUMBER": "1",
                    "MUSICBRAINZ_TRACKID": "recording-1",
                }
                probe = {
                    "format": {"format_name": "flac"},
                    "streams": [{"codec_type": "audio", "codec_name": "flac"}],
                }
                parsed = AudioTags(tags, probe)

                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags", return_value=parsed) as parse,
                    patch("app.playback.PlaybackManager") as playback,
                    patch.object(scanner, "_resolve_music_group") as resolve,
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)
                    self.assertEqual(parse.call_count, 1)
                    self.assertEqual(
                        playback.return_value.probe_entity.call_args.kwargs[
                            "audio_probes"
                        ],
                        {"Artist/Album/01. Track.flac": probe},
                    )
                    identity_before = db.execute(
                        "SELECT entity_id,entity_type,identity_key,identity_source,"
                        "identity_version,updated_at FROM music_identity_keys "
                        "ORDER BY entity_type,identity_key"
                    )
                    writer_before_unchanged = db.metrics()["writer_operations"]

                    parse.reset_mock()
                    playback.return_value.probe_entity.reset_mock()
                    resolve.reset_mock()
                    self._prepare_incremental_scan(scanner)
                    with (
                        patch("app.providers.MetadataService") as metadata,
                        patch.object(
                            scanner,
                            "_music_inventory_lookup",
                            side_effect=AssertionError(
                                "unchanged music scans must use prefetched inventory"
                            ),
                        ),
                        patch.object(
                            scanner,
                            "_replace_ids",
                            side_effect=AssertionError(
                                "unchanged music tracks must not reconcile IDs"
                            ),
                        ),
                        patch.object(scanner, "_publish_root") as publish,
                    ):
                        scanner._scan_music("library-1", root, "job-2", lambda: False)

                    parse.assert_not_called()
                    resolve.assert_not_called()
                    metadata.assert_not_called()
                    publish.assert_not_called()
                    playback.return_value.probe_entity.assert_not_called()
                    self.assertEqual(scanner._music_scan_stats["tagParses"], 0)
                    self.assertEqual(
                        scanner._music_scan_stats["contentFingerprintCount"], 0
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM music_file_inventory")[0][0],
                        1,
                    )
                    identity_unchanged = db.execute(
                        "SELECT entity_id,entity_type,identity_key,identity_source,"
                        "identity_version,updated_at FROM music_identity_keys "
                        "ORDER BY entity_type,identity_key"
                    )
                    self.assertEqual(identity_before, identity_unchanged)
                    self.assertEqual(
                        db.metrics()["writer_operations"], writer_before_unchanged
                    )
                    cover = album / "cover.jpg"
                    cover.write_bytes(b"cover")
                    resolve.reset_mock()
                    self._prepare_incremental_scan(scanner)
                    with (
                        patch("app.library.parse_audio_tags") as cover_parse,
                        patch.object(scanner, "_publish_root") as cover_publish,
                    ):
                        scanner._scan_music(
                            "library-1", root, "job-cover", lambda: False
                        )

                    cover_parse.assert_not_called()
                    resolve.assert_called_once()
                    release_id = db.execute(
                        "SELECT id FROM library_entities WHERE entity_type='release'"
                    )[0][0]
                    self.assertIn(release_id, scanner._scan_delta["artwork_changed"])
                    cover_publish.assert_called_once()
                    parse.reset_mock()
                    resolve.reset_mock()
                    changed_tags = AudioTags(
                        {**tags, "TITLE": "Changed"},
                        probe,
                    )
                    track.write_bytes(b"changed")
                    self._prepare_incremental_scan(scanner)
                    with (
                        patch(
                            "app.library.parse_audio_tags",
                            return_value=changed_tags,
                        ) as changed_parse,
                        patch("app.playback.PlaybackManager"),
                        patch.object(
                            scanner, "_resolve_music_group"
                        ) as changed_resolve,
                    ):
                        scanner._scan_music("library-1", root, "job-3", lambda: False)

                    changed_parse.assert_called_once_with(track)
                    changed_resolve.assert_called_once()
                    self.assertEqual(scanner._music_scan_stats["tagParses"], 1)

                    new_track = album / "02. New.flac"
                    new_track.write_bytes(b"new")
                    self._prepare_incremental_scan(scanner)
                    with (
                        patch(
                            "app.library.parse_audio_tags",
                            return_value=AudioTags(
                                {
                                    **tags,
                                    "TITLE": "New",
                                    "TRACKNUMBER": "2",
                                    "MUSICBRAINZ_TRACKID": "recording-2",
                                },
                                probe,
                            ),
                        ) as new_parse,
                        patch("app.playback.PlaybackManager"),
                        patch.object(scanner, "_resolve_music_group") as new_resolve,
                    ):
                        scanner._scan_music("library-1", root, "job-4", lambda: False)

                    new_parse.assert_called_once_with(new_track)
                    new_resolve.assert_called_once()
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM music_file_inventory")[0][0],
                        2,
                    )

        finally:
            db.close()

    def test_music_credit_materialization_deduplicates_and_is_idempotent(self):
        db, scanner = self._scanner_db()
        try:
            db.execute(
                "CREATE TABLE music_artist_credits("
                "track_id TEXT NOT NULL,artist_id TEXT NOT NULL,"
                "credit_order INTEGER NOT NULL,credited_name TEXT NOT NULL,"
                "PRIMARY KEY(track_id,artist_id))"
            )
            for entity_id, entity_type, relative_path, parent_id in (
                ("artist-1", "artist", "Artist", None),
                ("release-1", "release", "Artist/Album", "artist-1"),
                ("track-1", "track", "Artist/Album/01. Track.flac", "release-1"),
            ):
                db.execute(
                    "INSERT INTO library_entities(id,library_id,parent_id,entity_type,"
                    "relative_path,created_at,updated_at,match_status) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        entity_id,
                        "library-1",
                        parent_id,
                        entity_type,
                        relative_path,
                        "now",
                        "now",
                        "matched",
                    ),
                )

            scanner._music_local_metadata = {
                "release-1": {
                    "albumArtist": "Artist",
                    "artists": [{"name": "Artist"}, {"name": "Alias"}],
                    "contributingArtists": [
                        {"name": "Artist"},
                        {"name": "Alias"},
                    ],
                },
                "artist-1": {"title": "Artist"},
                "track-1": {},
            }
            scanner._music_artist_entities = {"alias": "artist-1"}
            scanner._scan_seen_ids = set()
            scanner._scan_refresh_root_ids = set()
            ingest = SimpleNamespace(locales=lambda: ["en"])
            tracks = [{"entity_id": "track-1", "local": {}}]

            with (
                patch.object(scanner, "_publish_root") as publish,
                patch.object(scanner, "_flush_publications"),
            ):
                scanner._materialize_music_artist_credits(
                    "library-1",
                    "artist-1",
                    "release-1",
                    tracks,
                    None,
                    ingest,
                    "job-1",
                    lambda: False,
                    resolve_provider_metadata=False,
                )
                first_writer_operations = db.metrics()["writer_operations"]
                scanner._music_local_artists_persisted = set()
                scanner._materialize_music_artist_credits(
                    "library-1",
                    "artist-1",
                    "release-1",
                    tracks,
                    None,
                    ingest,
                    "job-1",
                    lambda: False,
                    resolve_provider_metadata=False,
                )

            self.assertEqual(
                db.execute(
                    "SELECT artist_id,credit_order,credited_name "
                    "FROM music_artist_credits ORDER BY credit_order"
                ),
                [("artist-1", 0, "Artist")],
            )
            self.assertEqual(db.metrics()["writer_operations"], first_writer_operations)
            publish.assert_called_once_with("artist-1")
        finally:
            db.close()

    def test_music_identity_reconciliation_preserves_sparse_validated_ids(self):
        db, scanner = self._scanner_db()
        try:
            db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path,created_at,updated_at,match_status,match_confidence,match_method) "
                "VALUES('track-1','library-1','track','Artist/Album/01. Track.flac','now','now','matched',1.0,'explicit_id')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                ("track-1", "musicbrainz", "recording", "recording-1", 1),
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                ("track-1", "musicbrainz", "release_track", "release-track-1", 0),
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                ("track-1", "musicbrainz", "work", "work-1", 0),
            )

            self.assertFalse(
                scanner._replace_ids(
                    "track-1",
                    [
                        ("musicbrainz", "release_track", "release-track-1"),
                        ("musicbrainz", "work", "work-1"),
                    ],
                )
            )
            self.assertEqual(
                db.execute(
                    "SELECT provider,identifier_type,provider_id FROM entity_provider_ids "
                    "WHERE entity_id='track-1' ORDER BY identifier_type"
                ),
                [
                    ("musicbrainz", "recording", "recording-1"),
                    ("musicbrainz", "release_track", "release-track-1"),
                    ("musicbrainz", "work", "work-1"),
                ],
            )
            self.assertEqual(scanner._scan_provider_identity_changed, set())

            self.assertTrue(
                scanner._replace_ids(
                    "track-1",
                    [
                        ("musicbrainz", "release_track", "release-track-2"),
                        ("musicbrainz", "work", "work-1"),
                    ],
                )
            )
            self.assertEqual(
                db.execute(
                    "SELECT provider,identifier_type,provider_id FROM entity_provider_ids "
                    "WHERE entity_id='track-1' ORDER BY identifier_type"
                ),
                [
                    ("musicbrainz", "recording", "recording-1"),
                    ("musicbrainz", "release_track", "release-track-2"),
                    ("musicbrainz", "work", "work-1"),
                ],
            )
            self.assertEqual(scanner._scan_provider_identity_changed, {"track-1"})
        finally:
            db.close()

    def test_changed_music_track_only_resolves_its_targeted_group(self):
        db, scanner = self._scanner_db()
        try:
            self._enable_music_inventory(db)
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "Artist One" / "Album A"
                second = root / "Artist Two" / "Album B"
                first.mkdir(parents=True)
                second.mkdir(parents=True)
                first_track = first / "01. First.flac"
                second_track = second / "01. Second.flac"
                first_track.touch()
                second_track.touch()
                tags = {
                    first_track: {
                        "TITLE": "First",
                        "ALBUM": "Album A",
                        "ALBUMARTIST": "Artist One",
                    },
                    second_track: {
                        "TITLE": "Second",
                        "ALBUM": "Album B",
                        "ALBUMARTIST": "Artist Two",
                    },
                }
                resolved = []

                def resolve(*args):
                    resolved.append(args[6][0]["local"]["title"])

                self._prepare_incremental_scan(scanner)
                with (
                    patch(
                        "app.library.parse_audio_tags", side_effect=tags.__getitem__
                    ) as parse,
                    patch("app.playback.PlaybackManager"),
                    patch.object(scanner, "_resolve_music_group", side_effect=resolve),
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)
                    resolved.clear()
                    parse.reset_mock()

                    first_track.write_bytes(b"changed")
                    self._prepare_incremental_scan(scanner)
                    scanner._scan_music(
                        "library-1",
                        root,
                        "job-2",
                        lambda: False,
                        targets={"Artist One"},
                    )

                    self.assertEqual(resolved, ["First"])
                    self.assertEqual(parse.call_count, 1)
                    self.assertEqual(parse.call_args.args[0], first_track)
        finally:
            db.close()

    def test_music_album_groups_can_span_directories_without_splitting_identity(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                disc_one = root / "Artist" / "Album" / "Disc 1"
                disc_two = root / "Artist" / "Album" / "Disc 2"
                disc_one.mkdir(parents=True)
                disc_two.mkdir(parents=True)
                first = disc_one / "01. First.flac"
                second = disc_two / "02. Second.flac"
                first.touch()
                second.touch()
                tags = {
                    first: {
                        "TITLE": "First",
                        "ALBUM": "Album",
                        "ALBUMARTIST": "Artist",
                        "TRACKNUMBER": "1",
                    },
                    second: {
                        "TITLE": "Second",
                        "ALBUM": "Album",
                        "ALBUMARTIST": "Artist",
                        "TRACKNUMBER": "2",
                    },
                }

                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags", side_effect=tags.get),
                    patch("app.playback.PlaybackManager"),
                    patch.object(scanner, "_resolve_music_group"),
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)

                self.assertEqual(
                    db.execute(
                        "SELECT relative_path FROM library_entities WHERE entity_type='release'"
                    ),
                    [("Artist/Album",)],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE entity_type='track'"
                    )[0][0],
                    2,
                )
        finally:
            db.close()

    def test_music_directory_sidecar_stats_bypass_isolated_stat_fallback(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                album = root / "Artist" / "Album"
                album.mkdir(parents=True)
                track = album / "01. Track.flac"
                sidecar = album / "01. Track.en.srt"
                track.touch()
                sidecar.write_text("subtitle", encoding="utf-8")
                scanner._music_file_stats = {}

                scanner._music_directory_files(album)
                with patch(
                    "app.library._bounded_sidecar_stat",
                    side_effect=AssertionError("isolated stat should not run"),
                ):
                    result = scanner._files(
                        "entity-1",
                        root,
                        [sidecar],
                        discovered_stats=scanner._music_file_stats,
                    )

                self.assertEqual(result["added"], 1)
                self.assertEqual(
                    db.execute(
                        "SELECT size FROM media_files WHERE entity_id='entity-1'"
                    ),
                    [(len("subtitle"),)],
                )
        finally:
            db.close()

    def test_music_late_provider_id_reuses_the_published_album_entity(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                disc_one = root / "Artist" / "Album" / "Disc 1"
                disc_two = root / "Artist" / "Album" / "Disc 2"
                disc_one.mkdir(parents=True)
                disc_two.mkdir(parents=True)
                first = disc_one / "01. First.flac"
                second = disc_two / "02. Second.flac"
                first.touch()
                second.touch()
                tags = {
                    first: {
                        "TITLE": "First",
                        "ALBUM": "Album",
                        "ALBUMARTIST": "Artist",
                        "TRACKNUMBER": "1",
                    },
                    second: {
                        "TITLE": "Second",
                        "ALBUM": "Album",
                        "ALBUMARTIST": "Artist",
                        "TRACKNUMBER": "2",
                        "MUSICBRAINZ_ALBUMID": "release-1",
                    },
                }

                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags", side_effect=tags.get),
                    patch("app.playback.PlaybackManager"),
                    patch.object(scanner, "_resolve_music_group"),
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)

                self.assertEqual(
                    db.execute(
                        "SELECT id,relative_path FROM library_entities WHERE entity_type='release'"
                    ),
                    [
                        (
                            db.execute(
                                "SELECT id FROM library_entities WHERE entity_type='release'"
                            )[0][0],
                            "Artist/Album",
                        )
                    ],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM library_entities WHERE entity_type='track'"
                    )[0][0],
                    2,
                )
        finally:
            db.close()

    def test_music_sidecar_and_artwork_changes_dirty_only_the_own_group(self):
        db, scanner = self._scanner_db()
        try:
            self._enable_music_inventory(db)
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                album = root / "Artist" / "Album"
                album.mkdir(parents=True)
                track = album / "01. Track.flac"
                track.touch()
                tags = {
                    "TITLE": "Track",
                    "ALBUM": "Album",
                    "ALBUMARTIST": "Artist",
                }

                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags", return_value=tags),
                    patch("app.playback.PlaybackManager"),
                    patch.object(scanner, "_resolve_music_group"),
                ):
                    scanner._scan_music("library-1", root, "job-1", lambda: False)

                (album / "cover.jpg").write_bytes(b"cover")
                (album / "Album.nfo").write_text("", encoding="utf-8")
                self._prepare_incremental_scan(scanner)
                with (
                    patch("app.library.parse_audio_tags") as parse,
                    patch("app.library.LocalArtworkCache") as artwork,
                    patch.object(scanner, "_resolve_music_group") as resolve,
                ):
                    artwork.return_value.path.return_value = None
                    scanner._scan_music("library-1", root, "job-2", lambda: False)

                parse.assert_not_called()
                resolve.assert_called_once()
        finally:
            db.close()

    def test_parse_audio_inventory_opens_mutagen_once_and_returns_playback_probe(self):
        info = SimpleNamespace(
            length=123.5,
            bitrate=900000,
            sample_rate=48000,
            channels=2,
            codec="FLAC",
        )
        audio = SimpleNamespace(tags={"title": ["Track"]}, info=info)
        path = Path("Track.flac")

        with patch("mutagen.File", return_value=audio) as mutagen_file:
            inventory = parse_audio_inventory(path)

        mutagen_file.assert_called_once_with(path, easy=False)
        self.assertEqual(inventory.tags["TITLE"], "Track")
        self.assertEqual(inventory.tags["DURATIONSECONDS"], "123.5")
        self.assertEqual(inventory.probe["streams"][0]["codec_name"], "flac")
        self.assertEqual(inventory.probe["format"]["duration"], 123.5)

    def test_music_release_track_matching_uses_disc_position_title_and_duration(self):
        local = {
            "title": "Track",
            "discNumber": 2,
            "trackNumber": 3,
            "durationSeconds": 120.0,
        }
        candidate = LibraryScanner._music_release_track_candidate(
            local,
            [
                {
                    "id": "wrong",
                    "title": "Track",
                    "disc": 1,
                    "position": 3,
                    "durationSeconds": 120.0,
                },
                {
                    "id": "right",
                    "title": "Track",
                    "disc": 2,
                    "position": 3,
                    "durationSeconds": 121.0,
                },
            ],
            set(),
        )
        self.assertEqual(candidate["id"], "right")

    def test_music_recording_duration_difference_is_advisory(self):
        local = {
            "title": "First Love",
            "discNumber": 2,
            "trackNumber": 8,
            "durationSeconds": 261.7849,
        }
        candidate = {
            "id": "recording",
            "title": "First Love",
            "disc": 2,
            "position": 8,
            "durationSeconds": 452.306,
        }

        mismatches = LibraryScanner._music_recording_context_mismatches(
            local, candidate
        )

        self.assertEqual([mismatch["field"] for mismatch in mismatches], ["duration"])
        self.assertEqual(mismatches[0]["severity"], "advisory")
        self.assertTrue(
            LibraryScanner._music_recording_context_matches(local, candidate)
        )

    def test_music_track_documents_fall_back_to_local_positions(self):
        scanner = LibraryScanner.__new__(LibraryScanner)
        scanner._music_local_metadata = {
            "track-1": {
                "title": "Track",
                "album": "Album",
                "trackNumber": 3,
                "discNumber": 2,
            }
        }
        release_documents = {
            "release-1": {
                "en": {
                    "providerId": "release-mbid",
                    "title": "Album",
                    "tracks": [{"id": "track-1", "title": "Track"}],
                }
            }
        }

        values = scanner._music_track_documents(
            "track-1",
            "release-1",
            "track-1",
            release_documents,
            MagicMock(),
            ["en"],
        )

        self.assertEqual(values["en"]["discNumber"], 2)
        self.assertEqual(values["en"]["trackNumber"], 3)

    def test_jellyfin_style_provider_ids_are_extracted(self):
        self.assertEqual(
            provider_ids("The Matrix (1999) [tmdbid-603] [tvdbid-Movie-123]"),
            [("tmdb", "movie", "603"), ("tvdb", "series", "Movie-123")],
        )

    def test_guessit_fallback_reads_season_and_episode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Show - S02E03 - Episode.mkv"
            path.touch()
            parsed = guess_media(path)
            self.assertEqual(int(parsed["season"]), 2)
            self.assertEqual(int(parsed["episode"]), 3)

    def test_episode_names_support_arbitrarily_long_season_and_episode_numbers(self):
        match = EPISODE_RE.search("Example - S101E289.mkv")
        self.assertIsNotNone(match)
        self.assertEqual(
            (match.group("season"), match.group("episode")), ("101", "289")
        )
        match = EPISODE_RE.search("Example - S12345E67890-E67891.mkv")
        self.assertIsNotNone(match)
        self.assertEqual(
            (match.group("season"), match.group("episode"), match.group("end")),
            ("12345", "67890", "67891"),
        )

    def test_series_scan_maps_episode_files_to_parent_season_directories(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, library_id TEXT NOT NULL, parent_id TEXT, entity_type TEXT NOT NULL, relative_path TEXT, season_number INTEGER, episode_number INTEGER, episode_end_number INTEGER, disc_number INTEGER, track_number INTEGER, created_at TEXT, updated_at TEXT, match_status TEXT DEFAULT 'unresolved', match_confidence REAL, match_method TEXT)"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER)"
        )
        db.execute(
            "CREATE TABLE media_files (id TEXT PRIMARY KEY, entity_id TEXT, relative_path TEXT, role TEXT, language TEXT, flags TEXT, size INTEGER, modified_ns INTEGER)"
        )
        db.execute(
            "CREATE TABLE library_jobs (id TEXT PRIMARY KEY, progress_current INTEGER, progress_total INTEGER, message TEXT)"
        )
        db.execute("INSERT INTO library_jobs(id) VALUES('job-1')")
        store = LibraryStore.__new__(LibraryStore)
        store.db = db
        scanner = LibraryScanner(store)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            season = root / "Example" / "Season 1"
            specials = root / "Example" / "Specials"
            season.mkdir(parents=True)
            specials.mkdir(parents=True)
            (season / "Example - S101E289.mkv").touch()
            (specials / "Example - S00E12345.mkv").touch()
            with (
                patch("app.providers.MetadataService", return_value=MagicMock()),
                patch.object(
                    scanner, "_resolve_series_root", return_value=None
                ) as resolve,
                patch.object(scanner, "_resolve_season_metadata"),
            ):
                scanner._scan_series(
                    "library-1", root, "job-1", lambda: False, resolve_immediately=True
                )

        rows = db.execute(
            "SELECT e.season_number,e.episode_number,s.season_number FROM library_entities e JOIN library_entities s ON s.id=e.parent_id WHERE e.entity_type='episode' ORDER BY e.episode_number"
        )
        self.assertEqual(rows, [(1, 289, 1), (0, 12345, 0)])
        self.assertEqual(resolve.call_count, 1)
        db.close()

    def test_tv_scan_resolves_series_and_each_season_in_numeric_order(self):
        db, scanner = self._scanner_db()
        events = []
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "Example" / "Season 1"
                second = root / "Example" / "Season 2"
                first.mkdir(parents=True)
                second.mkdir(parents=True)
                (second / "Example - S02E02.mkv").touch()
                (second / "Example - S02E01.mkv").touch()
                (first / "Example - S01E02.mkv").touch()
                (first / "Example - S01E01.mkv").touch()

                def resolve_root(*args, **kwargs):
                    events.append("series")
                    return {"children": []}

                def resolve_season(*args, **kwargs):
                    season_id = args[2]
                    season_number = db.execute(
                        "SELECT season_number FROM library_entities WHERE id=?",
                        (season_id,),
                    )[0][0]
                    children = db.execute(
                        "SELECT episode_number FROM library_entities WHERE parent_id=? ORDER BY episode_number",
                        (season_id,),
                    )
                    self.assertTrue(children)
                    events.append((season_number, [row[0] for row in children]))

                with (
                    patch("app.providers.MetadataService", return_value=MagicMock()),
                    patch.object(
                        scanner, "_resolve_series_root", side_effect=resolve_root
                    ),
                    patch.object(
                        scanner, "_resolve_season_metadata", side_effect=resolve_season
                    ),
                ):
                    scanner._scan_series(
                        "library-1",
                        root,
                        "job-1",
                        lambda: False,
                        resolve_immediately=True,
                    )

            self.assertEqual(events, ["series", (1, [1, 2]), (2, [1, 2])])
        finally:
            db.close()

    def test_image_fallback_order_is_requested_no_language_english_any(self):
        images = [
            {"type": PRIMARY, "language": "fr", "url": "fr"},
            {"type": PRIMARY, "language": "en", "url": "en"},
            {"type": PRIMARY, "language": None, "url": "neutral"},
            {"type": PRIMARY, "language": "ja", "url": "ja"},
        ]
        self.assertEqual(choose_image(images, "ja-JP", PRIMARY)["url"], "ja")
        self.assertEqual(choose_image(images, "en", PRIMARY)["url"], "en")
        self.assertEqual(choose_image(images, "de-DE", PRIMARY)["url"], "neutral")
        with self.assertRaises(ValueError):
            choose_image(images, "en", "Thumb")

    def test_image_selection_preserves_provider_order_over_local_score(self):
        images = [
            {
                "type": PRIMARY,
                "language": "en",
                "url": "first",
                "score": 0,
                "width": 100,
            },
            {
                "type": PRIMARY,
                "language": "en",
                "url": "second",
                "score": 100,
                "width": 4000,
            },
        ]
        self.assertEqual(choose_image(images, "en", PRIMARY)["url"], "first")

    def test_image_fallback_does_not_prefer_an_unrequested_language(self):
        images = [
            {"type": PRIMARY, "language": "fr", "url": "fr"},
            {"type": PRIMARY, "language": "de", "url": "de"},
        ]
        self.assertIsNone(choose_image(images, "es", PRIMARY))

    def test_tvdb_artwork_keeps_raw_code_and_normalizes_catalog_code(self):
        images, _ = _tvdb_images(
            "series",
            {
                "artworks": [
                    {"type": "poster", "language": "provider-jpn", "image": "poster"}
                ]
            },
            lambda value: "ja" if value == "provider-jpn" else value,
        )
        self.assertEqual(images[0]["language"], "ja")
        self.assertEqual(images[0]["providerLanguage"], "provider-jpn")

    def test_metadata_cache_rejects_legacy_image_language_payloads(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE metadata_cache (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT, PRIMARY KEY(provider,entity_type,provider_id,locale))"
        )
        cache = MetadataCache.__new__(MetadataCache)
        cache.db = db
        db.execute(
            "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
            (
                "tvdb",
                "series",
                "1",
                "en",
                '{"title":"Legacy","images":[{"type":"Primary","language":null,"url":"legacy"}]}',
                "2020-01-01",
                "2999-01-01",
            ),
        )
        self.assertIsNone(cache.get("tvdb", "series", "1", "en"))
        cache.put("tvdb", "series", "1", "en", {"title": "Current", "images": []})
        current = cache.get("tvdb", "series", "1", "en")
        self.assertEqual(current["_imageLanguageSchema"], IMAGE_LANGUAGE_SCHEMA)
        db.close()

    def test_library_search_uses_trigrams_and_requested_locale_titles(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, library_id TEXT NOT NULL, parent_id TEXT, entity_type TEXT NOT NULL, relative_path TEXT)"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER)"
        )
        db.execute(
            "CREATE TABLE metadata_cache (provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT, PRIMARY KEY(provider,entity_type,provider_id,locale))"
        )
        db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?)",
            ("gintama", "library-1", None, "series", "shows/entry-001"),
        )
        db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?)",
            ("ghost", "library-1", None, "series", "shows/entry-002"),
        )
        db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?)",
            ("child", "library-1", "gintama", "season", "shows/entry-001/season-1"),
        )
        db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            ("gintama", "tvdb", "series", "1", 1),
        )
        db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            ("ghost", "tvdb", "series", "2", 1),
        )
        cache = MetadataCache.__new__(MetadataCache)
        cache.db = db
        cache.put(
            "tvdb",
            "series",
            "1",
            "en",
            {"title": "Gintama - Mr. Ginpachi's Zany Class", "images": []},
        )
        MetadataSearchProjection(db).project(
            "tvdb",
            "series",
            "1",
            "en",
            {"title": "Gintama - Mr. Ginpachi's Zany Class"},
        )
        cache.put("tvdb", "series", "1", "ja", {"title": "銀魂", "images": []})
        MetadataSearchProjection(db).project(
            "tvdb", "series", "1", "ja", {"title": "銀魂"}
        )
        cache.put("tvdb", "series", "2", "en", {"title": "07-Ghost", "images": []})
        MetadataSearchProjection(db).project(
            "tvdb", "series", "2", "en", {"title": "07-Ghost"}
        )

        self.assertEqual(
            library_routes._rank_library_item_ids(
                db, "library-1", None, "en", "gintma"
            ),
            ["gintama", "ghost"],
        )
        self.assertEqual(
            library_routes._rank_library_item_ids(
                db, "library-1", None, "en", "07 ghost"
            ),
            ["ghost", "gintama"],
        )
        self.assertEqual(
            library_routes._rank_library_item_ids(db, "library-1", None, "ja", "銀魂"),
            ["gintama"],
        )
        self.assertEqual(
            library_routes._rank_library_item_ids(db, "library-1", None, "en", "銀魂"),
            [],
        )
        self.assertNotIn(
            "child",
            library_routes._rank_library_item_ids(
                db, "library-1", None, "en", "season"
            ),
        )
        db.close()

    def test_preview_image_cache_miss_does_not_hydrate_provider_metadata(self):
        item = {
            "id": "entity-1",
            "libraryId": "library-1",
            "type": "movie",
            "providerIds": [{"provider": "tmdb", "id": "603"}],
        }
        with (
            patch.object(library_routes, "require_admin"),
            patch.object(library_routes, "_entity", return_value=item),
            patch.object(
                library_routes.store,
                "get",
                return_value={"id": "library-1", "directory": None},
            ),
            patch.object(library_routes.store.db, "execute", return_value=[]),
            patch.object(
                library_routes, "_metadata_for", return_value=None
            ) as metadata,
        ):
            response = asyncio.run(
                library_routes.get_image(
                    "entity-1",
                    imageType=PRIMARY,
                    locale="en",
                    Username="admin",
                    TOKEN="token",
                )
            )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.headers["retry-after"], "2")
        metadata.assert_called_once_with(item, "en", False, False)

    def test_metadata_language_update_queues_existing_entity_backfill(self):
        settings = MagicMock()
        settings.update.return_value = {
            "locales": ["en", "zh-TW"],
            "preferNoLanguageForBackdrop": True,
        }
        with (
            patch.object(library_routes, "require_admin"),
            patch.object(
                library_routes, "MetadataLanguageSettings", return_value=settings
            ),
            patch.object(
                library_routes.scheduler,
                "enqueue_metadata_refresh",
                return_value={"id": "run-1"},
            ) as refresh,
        ):
            response = asyncio.run(
                library_routes.update_metadata_languages(
                    _JsonRequest(
                        {
                            "locales": ["en", "zh-TW"],
                            "preferNoLanguageForBackdrop": True,
                        }
                    ),
                    Username="admin",
                    TOKEN="token",
                )
            )
        self.assertEqual(response["locales"], ["en", "zh-TW"])
        self.assertTrue(response["preferNoLanguageForBackdrop"])
        settings.update.assert_called_once_with(["en", "zh-TW"], True)
        refresh.assert_called_once_with({"refreshAll": True})

    def test_metadata_language_update_preserves_option_when_omitted(self):
        settings = MagicMock()
        settings.update.return_value = {
            "locales": ["en"],
            "preferNoLanguageForBackdrop": True,
        }
        with (
            patch.object(library_routes, "require_admin"),
            patch.object(
                library_routes, "MetadataLanguageSettings", return_value=settings
            ),
            patch.object(
                library_routes.scheduler,
                "enqueue_metadata_refresh",
                return_value={"id": "run-1"},
            ),
        ):
            response = asyncio.run(
                library_routes.update_metadata_languages(
                    _JsonRequest({"locales": ["en"]}),
                    Username="admin",
                    TOKEN="token",
                )
            )

        self.assertTrue(response["preferNoLanguageForBackdrop"])
        settings.update.assert_called_once_with(["en"])

    def test_explicit_metadata_refresh_queues_existing_entity_backfill(self):
        with (
            patch.object(library_routes, "require_admin"),
            patch.object(
                library_routes.scheduler,
                "enqueue_metadata_refresh",
                return_value={"id": "run-1"},
            ) as refresh,
        ):
            response = asyncio.run(
                library_routes.refresh_metadata(Username="admin", TOKEN="token")
            )
        self.assertEqual(response, {"backfill": {"id": "run-1"}})
        refresh.assert_called_once_with()

    def test_sparse_refresh_settings_endpoint_uses_control_lane(self):
        expected = {"itemTypes": {"movie": {"enabled": False}}}
        with (
            patch.object(library_routes, "require_admin"),
            patch.object(
                library_routes,
                "_get_metadata_refresh_settings_sync",
                return_value=expected,
            ) as get_settings,
        ):
            response = asyncio.run(
                library_routes.metadata_refresh_settings(
                    Username="admin", TOKEN="token"
                )
            )

        self.assertEqual(response, expected)
        get_settings.assert_called_once_with()

    def test_sparse_refresh_settings_are_saved_without_queueing_a_run(self):
        values = {"pretend": True}
        expected = {"pretend": True}
        with (
            patch.object(library_routes, "require_admin"),
            patch.object(
                library_routes,
                "_update_metadata_refresh_settings_sync",
                return_value=expected,
            ) as update_settings,
        ):
            response = asyncio.run(
                library_routes.update_metadata_refresh_settings(
                    _JsonRequest(values), Username="admin", TOKEN="token"
                )
            )

        self.assertEqual(response, expected)
        update_settings.assert_called_once_with(values)

    def test_manual_metadata_refresh_accepts_full_mode(self):
        with (
            patch.object(library_routes, "require_admin"),
            patch.object(
                library_routes.scheduler,
                "enqueue_metadata_refresh",
                return_value={"id": "run-1"},
            ) as refresh,
        ):
            response = asyncio.run(
                library_routes.refresh_metadata(
                    _JsonRequest({"refreshAll": True}),
                    Username="admin",
                    TOKEN="token",
                )
            )

        self.assertEqual(response, {"backfill": {"id": "run-1"}})
        refresh.assert_called_once_with({"refreshAll": True})

    def test_item_metadata_refresh_forces_all_locales_assets_and_publication(self):
        ingest = MagicMock()
        ingest.locales.return_value = ["en", "ja"]
        model = MagicMock()
        item = {
            "id": "series-1",
            "type": "series",
            "providerIds": [
                {"provider": "tvdb", "id": "100"},
                {"provider": "tmdb", "id": "200"},
            ],
        }
        with (
            patch.object(library_routes, "_entity", return_value=item),
            patch.object(library_routes, "MetadataService") as service_type,
            patch.object(
                library_routes, "MetadataIngestService", return_value=ingest
            ) as ingest_type,
            patch("app.catalog_read_model.CatalogReadModel", return_value=model),
        ):
            result = library_routes._refresh_item_metadata_sync("series-1")

        ingest_type.assert_called_once_with(
            service_type.return_value, background_assets=False
        )
        self.assertEqual(ingest.ingest_locales.call_count, 2)
        ingest.ingest_locales.assert_any_call(
            "tvdb", "series", "100", ["en", "ja"], force=True
        )
        ingest.ingest_locales.assert_any_call(
            "tmdb", "series", "200", ["en", "ja"], force=True
        )
        model.refresh_roots.assert_called_once_with(["series-1"])
        self.assertEqual(result["state"], "completed")

    def test_item_metadata_refresh_endpoint_runs_off_event_loop(self):
        expected = {"itemId": "movie-1", "state": "completed"}
        with (
            patch.object(library_routes, "require_admin"),
            patch.object(
                library_routes, "_refresh_item_metadata_sync", return_value=expected
            ) as refresh,
        ):
            result = asyncio.run(
                library_routes.refresh_item_metadata(
                    "movie-1", Username="admin", TOKEN="token"
                )
            )

        self.assertEqual(result, expected)
        refresh.assert_called_once_with("movie-1")

    def test_local_image_names_are_matched_to_canonical_artwork_types(self):
        self.assertTrue(
            library_routes._local_image_for_type("Series/poster.jpg", "Primary")
        )
        self.assertTrue(
            library_routes._local_image_for_type("Series/fanart.jpg", "Backdrop")
        )
        self.assertFalse(
            library_routes._local_image_for_type("Series/fanart.jpg", "Primary")
        )
        self.assertFalse(
            library_routes._local_image_for_type("Series/poster.jpg", "Backdrop")
        )

    def test_nfo_metadata_parser_reads_video_fields_people_and_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "movie.nfo"
            path.write_text(
                """<movie>
                    <title>Local Movie</title>
                    <originaltitle>Original Movie</originaltitle>
                    <plot>A local plot.</plot>
                    <premiered>2025-03-04</premiered>
                    <runtime>2h 10m</runtime>
                    <genre>Drama</genre><genre>Drama</genre>
                    <studio>Local Studio</studio>
                    <uniqueid type="tmdb">123</uniqueid>
                    <uniqueid type="imdb">tt123</uniqueid>
                    <actor><name>Actor One</name><role>Hero</role><order>1</order></actor>
                    <director>Director One</director>
                </movie>""",
                encoding="utf-8",
            )

            document = parse_nfo_metadata(path, "movie")
            ids = parse_nfo_ids(path, "movie")

        self.assertEqual(document["title"], "Local Movie")
        self.assertEqual(document["originalTitle"], "Original Movie")
        self.assertEqual(document["releaseDate"], "2025-03-04")
        self.assertEqual(document["runtimeMinutes"], 130)
        self.assertEqual(document["tags"], ["Drama"])
        self.assertEqual(
            ids,
            [("tmdb", "movie", "123"), ("imdb", "imdb", "tt123")],
        )
        self.assertEqual(document["people"][0]["name"], "Actor One")
        self.assertEqual(document["people"][0]["role"], "Hero")

    def test_nfo_metadata_parser_reads_music_id_tags_and_artwork_variants(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "album.nfo"
            path.write_text(
                """<album>
                    <title>Local Album</title>
                    <albumartist>Artist One</albumartist>
                    <artist>Artist One</artist><artist>Artist Two</artist>
                    <musicbrainzalbumid>release-1</musicbrainzalbumid>
                    <genre>Jazz</genre><year>2024</year>
                </album>""",
                encoding="utf-8",
            )

            document = parse_nfo_metadata(path, "release")
            ids = parse_nfo_ids(path, "release")

        self.assertEqual(document["title"], "Local Album")
        self.assertEqual(document["albumArtist"], "Artist One")
        self.assertEqual(
            [value["name"] for value in document["artists"]],
            ["Artist One", "Artist Two"],
        )
        self.assertEqual(ids, [("musicbrainz", "release", "release-1")])

        from app.local_metadata import local_artwork_type

        self.assertEqual(local_artwork_type("poster-2.jpg"), "Primary")
        self.assertEqual(local_artwork_type("fanart_03.webp"), "Backdrop")
        self.assertEqual(local_artwork_type("clear-logo.png"), "Logo")

    def test_nfo_parser_ignores_malformed_and_oversized_files(self):
        with tempfile.TemporaryDirectory() as directory:
            malformed = Path(directory) / "bad.nfo"
            malformed.write_text("<movie>", encoding="utf-8")
            oversized = Path(directory) / "large.nfo"
            oversized.write_bytes(b"x" * (4 * 1024 * 1024 + 1))

            self.assertEqual(parse_nfo_metadata(malformed, "movie"), {})
            self.assertEqual(parse_nfo_ids(oversized, "movie"), [])

    def test_nfo_parser_ignores_document_type_declarations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "movie.nfo"
            path.write_text(
                "<!DOCTYPE movie><movie><title>Local Movie</title>"
                '<uniqueid type="tmdb">123</uniqueid></movie>',
                encoding="utf-8",
            )

            self.assertEqual(parse_nfo_metadata(path, "movie"), {})
            self.assertEqual(parse_nfo_ids(path, "movie"), [])

    def test_movie_scan_persists_nfo_as_local_metadata_and_media_role(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "Movie"
                movie.mkdir()
                (movie / "Movie.mkv").write_bytes(b"video")
                (movie / "movie.nfo").write_text(
                    "<movie><title>Edited title</title>"
                    "<plot>Edited plot</plot><uniqueid type='tmdb'>77</uniqueid></movie>",
                    encoding="utf-8",
                )
                self._prepare_incremental_scan(scanner)
                with patch.object(scanner, "_resolve_movie_row"):
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)

                entity_id = db.execute(
                    "SELECT id FROM library_entities WHERE entity_type='movie'"
                )[0][0]
                self.assertEqual(
                    db.execute(
                        "SELECT role FROM media_files WHERE entity_id=? AND relative_path='Movie/movie.nfo'",
                        (entity_id,),
                    ),
                    [("metadata",)],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT provider,identifier_type,provider_id FROM entity_provider_ids WHERE entity_id=? ORDER BY provider",
                        (entity_id,),
                    ),
                    [("local", "movie", entity_id), ("tmdb", "movie", "77")],
                )
                payload = db.execute(
                    "SELECT payload FROM metadata_cache WHERE provider='local' AND entity_type='movie' AND provider_id=?",
                    (entity_id,),
                )[0][0]
                self.assertEqual(json.loads(payload)["title"], "Edited title")
        finally:
            db.close()

    def test_flat_movie_nfo_only_attaches_to_a_unique_same_stem(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ("Paired.mp4", "Unpaired.mp4", "Twin.mp4", "Twin.mkv"):
                    (root / name).write_bytes(b"video")
                (root / "Paired.NFO").write_text(
                    "<movie><title>Paired override</title></movie>",
                    encoding="utf-8",
                )
                for name in ("Twin.nfo", "movie.nfo"):
                    (root / name).write_text(
                        "<movie><title>Do not assign</title></movie>",
                        encoding="utf-8",
                    )
                self._prepare_incremental_scan(scanner)
                with patch.object(scanner, "_resolve_movie_row"):
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)

                self.assertEqual(
                    db.execute(
                        "SELECT e.relative_path,f.relative_path FROM media_files f "
                        "JOIN library_entities e ON e.id=f.entity_id WHERE f.role='metadata'"
                    ),
                    [("Paired.mp4", "Paired.NFO")],
                )
                payload = db.execute(
                    "SELECT payload FROM metadata_cache WHERE provider='local'"
                )
                self.assertEqual(
                    [json.loads(row[0])["title"] for row in payload],
                    ["Paired override"],
                )
        finally:
            db.close()

    def test_flat_movie_sidecar_targets_include_movie_for_edit_and_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / "Paired.mp4"
            movie.touch()
            (root / "Neighbor.mp4").touch()
            nfo = movie.with_suffix(".nfo")
            nfo.touch()

            for event in ("edit", "delete"):
                with self.subTest(event=event):
                    if event == "delete":
                        nfo.unlink()
                    targets, entries = LibraryScanner._movie_reconcile_targets(
                        root, {nfo.name}
                    )
                    self.assertEqual(targets, {nfo.name, movie.name})
                    self.assertEqual(
                        set(LibraryScanner._flat_movie_nfos(entries)),
                        {movie} if event == "edit" else set(),
                    )

    def test_flat_movie_subtitles_follow_unique_longest_source_stem(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ("Film.mp4", "Film.Extended.mp4", "Twin.mp4", "Twin.mkv"):
                    (root / name).write_bytes(b"video")
                for name in (
                    "Film.en.forced.srt",
                    "Film.Extended.en.hi.srt",
                    "Filmish.en.srt",
                    "Twin.en.srt",
                ):
                    (root / name).write_text("subtitle", encoding="utf-8")
                self._prepare_incremental_scan(scanner)
                with patch.object(scanner, "_resolve_movie_row"):
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)
                rows = db.execute(
                    "SELECT e.relative_path,f.relative_path FROM media_files f "
                    "JOIN library_entities e ON e.id=f.entity_id WHERE f.role='subtitle' ORDER BY f.relative_path"
                )
                self.assertEqual(
                    rows,
                    [
                        ("Film.Extended.mp4", "Film.Extended.en.hi.srt"),
                        ("Film.mp4", "Film.en.forced.srt"),
                    ],
                )
                sidecar = root / "Film.en.forced.srt"
                sidecar.unlink()
                targets, _ = LibraryScanner._movie_reconcile_targets(
                    root, {sidecar.name}
                )
                self.assertIn("Film.mp4", targets)
                self.assertNotIn("Film.Extended.mp4", targets)
        finally:
            db.close()

    def test_embedded_album_title_survives_local_only_scan(self):
        db, scanner = self._scanner_db()
        self.addCleanup(db.close)
        self._prepare_incremental_scan(scanner)
        scanner._music_local_metadata = {}
        db.execute(
            "INSERT INTO library_entities(id,library_id,entity_type,relative_path) "
            "VALUES('album','library-1','release','Release')"
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(scanner, "_project_local_nfo") as project,
        ):
            root = Path(directory)

            def persist():
                return scanner._persist_nfo_metadata(
                    "album", "release", root, [], base_document={"title": "Local Album"}
                )

            self.assertTrue(persist())
            self.assertEqual(project.call_args.args[2]["title"], "Local Album")
            self.assertFalse(persist())
            project.assert_called_once()

    def test_removing_nfo_reprojects_before_unlinking_local_identity(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                movie = root / "Paired.mp4"
                movie.touch()
                nfo = movie.with_suffix(".nfo")
                nfo.write_text(
                    "<movie><title>Paired override</title></movie>",
                    encoding="utf-8",
                )
                self._prepare_incremental_scan(scanner)
                with patch.object(scanner, "_resolve_movie_row"):
                    scanner._scan_movies("library-1", root, "job-1", lambda: False)
                [(entity_id,)] = db.execute("SELECT id FROM library_entities")
                nfo.unlink()

                def assert_projection_inputs(target, entity_type, payload):
                    self.assertEqual(
                        (target, entity_type, payload), (entity_id, "movie", {})
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT entity_id FROM entity_provider_ids WHERE provider='local'"
                        ),
                        [(entity_id,)],
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT payload FROM metadata_cache WHERE provider='local'"
                        ),
                        [],
                    )

                with patch.object(
                    scanner, "_project_local_nfo", side_effect=assert_projection_inputs
                ) as project:
                    scanner._persist_nfo_metadata(entity_id, "movie", movie, [movie])

                project.assert_called_once()
                self.assertEqual(
                    db.execute(
                        "SELECT entity_id FROM entity_provider_ids WHERE provider='local'"
                    ),
                    [],
                )
        finally:
            db.close()

    def test_generic_episode_nfo_is_assigned_when_directory_has_one_episode(self):
        db, scanner = self._scanner_db()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                series = root / "Example"
                season = series / "Season 1"
                season.mkdir(parents=True)
                episode = season / "Example - S01E01.mkv"
                episode.write_bytes(b"video")
                nfo = season / "episode.nfo"
                nfo.write_text(
                    "<episodedetails><title>Local episode</title></episodedetails>",
                    encoding="utf-8",
                )

                plan = scanner._series_episode_plan(
                    root,
                    series,
                    lambda: False,
                    list(series.iterdir()),
                )
                episode_files = plan[0][2][0][-1]
                self.assertIn(nfo, [path for path, _file_stat in episode_files])
        finally:
            db.close()

    def test_primary_image_candidates_include_series_for_seasons_and_episodes(self):
        values = {
            "episode": {
                "id": "episode-1",
                "type": "episode",
                "parentId": "season-1",
            },
            "season-1": {
                "id": "season-1",
                "type": "season",
                "parentId": "series-1",
            },
            "series-1": {"id": "series-1", "type": "series", "parentId": None},
        }
        with patch.object(library_routes, "_entity", side_effect=values.__getitem__):
            self.assertEqual(
                [
                    value["id"]
                    for value in library_routes._image_entities(
                        values["episode"], "Primary"
                    )
                ],
                ["episode-1", "season-1", "series-1"],
            )
            self.assertEqual(
                [
                    value["id"]
                    for value in library_routes._image_entities(
                        values["episode"], "Backdrop"
                    )
                ],
                ["episode-1"],
            )

    def test_provider_match_rejects_ambiguous_candidates(self):
        with self.assertRaises(ProviderError):
            _select_match(
                [
                    {"providerId": "1", "title": "Example Show", "year": "2020"},
                    {"providerId": "2", "title": "Example Show", "year": "2020"},
                ],
                "Example Show",
                "2020",
            )

    def test_tmdb_normalization_keeps_common_fields_and_external_ids(self):
        value = TMDBClient({}, "api_key").normalize(
            "series",
            "10",
            {
                "name": "Example",
                "first_air_date": "2020-01-02",
                "overview": "Overview",
                "genres": [{"name": "Drama"}],
                "original_language": "ja",
                "vote_average": 8.2,
                "external_ids": {"tvdb_id": 42, "imdb_id": "tt1"},
            },
        )
        self.assertEqual(value["year"], "2020")
        self.assertEqual(value["tags"], ["Drama"])
        self.assertEqual(value["communityRating"], 8.2)
        self.assertEqual(value["images"], [])
        self.assertEqual({item["provider"] for item in value["ids"]}, {"tvdb", "imdb"})

    def test_tvdb_normalization_maps_themoviedb_remote_id_for_series(self):
        value = TVDBClient({"apiKey": "test"}).normalize(
            "series",
            "88651",
            {
                "data": {
                    "name": "07-Ghost",
                    "remoteIds": [
                        {"sourceName": "TheMovieDB.com", "id": "21855"},
                        {"sourceName": "IMDB", "id": "tt1424033"},
                    ],
                }
            },
        )
        self.assertEqual(
            value["ids"],
            [
                {"provider": "tmdb", "identifierType": "series", "id": "21855"},
                {"provider": "imdb", "identifierType": "imdb", "id": "tt1424033"},
            ],
        )

    def test_tvdb_details_requests_english_translation_explicitly(self):
        client = TVDBClient({"apiKey": "test"})
        TVDBClient._language_codes_loaded = False
        TVDBClient._language_catalog = ProviderLanguageCatalog()
        with patch.object(
            client,
            "_request",
            return_value={"data": [{"id": "eng", "shortCode": "en"}]},
        ) as request:
            self.assertEqual(client._language_code("en"), "eng")
        with patch.object(
            client,
            "_request",
            side_effect=[
                {"data": {"name": "Default title"}},
                {"data": {"name": "English title"}},
            ],
        ) as request:
            payload = client.details("series", "436603", "en")
        self.assertEqual(payload["translation"], {"name": "English title"})
        self.assertEqual(
            request.call_args_list[1].args[0], "/series/436603/translations/eng"
        )

    def test_tvdb_missing_translation_keeps_extended_metadata(self):
        client = TVDBClient({"apiKey": "test"})
        with patch.object(
            client,
            "_request",
            side_effect=[
                {"data": {"name": "Default title"}},
                ProviderError("404 Not Found"),
            ],
        ) as request:
            payload = client.details("season", "489132", "en")
        self.assertNotIn("translation", payload)
        self.assertEqual(payload["data"]["name"], "Default title")
        self.assertEqual(request.call_count, 2)

    def test_tvdb_fetches_extended_metadata_once_for_all_locales(self):
        client = TVDBClient({"apiKey": "test"})

        def request(path, params=None):
            if path == "/episodes/10/extended":
                return {"data": {"name": "Default title"}}
            language = path.rsplit("/", 1)[-1]
            return {"data": {"name": f"Title {language}"}}

        with (
            patch.object(client, "_language_code", side_effect=lambda value: value),
            patch.object(client, "_request", side_effect=request) as provider_request,
        ):
            payloads = client.details_all_locales(
                "episode", "10", ["en", "ja", "zh-TW"]
            )

        paths = [call.args[0] for call in provider_request.call_args_list]
        self.assertEqual(paths.count("/episodes/10/extended"), 1)
        self.assertEqual(
            {payloads[locale]["translation"]["name"] for locale in payloads},
            {"Title en", "Title ja", "Title zh-TW"},
        )

    def test_tvdb_original_language_is_normalized_to_canonical_locale(self):
        client = TVDBClient({"apiKey": "test"})
        value = client.normalize(
            "series",
            "1",
            {"data": {"name": "Example", "originalLanguage": "eng"}},
        )
        self.assertEqual(value["originalLanguage"], "en")

    def test_tvdb_overview_translation_codes_are_not_used_as_overview(self):
        client = TVDBClient({"apiKey": "test"})
        with patch("app.providers._tvdb_images", return_value=([], [])):
            value = client.normalize(
                "episode",
                "1",
                {
                    "data": {
                        "name": "Example episode",
                        "overview": "eng",
                        "overviewTranslations": ["eng", "jpn"],
                    }
                },
            )
        self.assertIsNone(value["overview"])

    def test_tvdb_normalization_preserves_localized_trailer_url(self):
        client = TVDBClient({"apiKey": "test"})
        with (
            patch.object(
                client,
                "_language_code_for_artwork",
                side_effect=lambda value: {"eng": "en", "jpn": "ja"}.get(value, value),
            ),
            patch("app.providers._tvdb_images", return_value=([], [])),
        ):
            value = client.normalize(
                "series",
                "436603",
                {
                    "data": {
                        "name": "Example",
                        "trailers": [
                            {
                                "name": "Japanese trailer",
                                "url": "https://youtu.be/ja",
                                "language": "jpn",
                            }
                        ],
                    }
                },
            )
        self.assertEqual(value["trailers"][0]["url"], "https://youtu.be/ja")
        self.assertEqual(value["trailers"][0]["language"], "ja")

    def test_tmdb_details_maps_short_locale_to_provider_language(self):
        client = TMDBClient({"value": "test"})
        TMDBClient._language_codes_loaded = False
        TMDBClient._language_catalog = ProviderLanguageCatalog()
        with patch.object(
            client,
            "_request",
            side_effect=[[{"iso_639_1": "ja"}], ["ja-JP"], {"name": "Example"}],
        ) as request:
            client.details("series", "10", "ja")
        self.assertEqual(
            request.call_args_list[2].kwargs["params"]["language"], "ja-JP"
        )
        self.assertEqual(
            request.call_args_list[2].kwargs["params"]["include_image_language"],
            "ja-JP,ja,null",
        )

    def test_tmdb_details_includes_english_and_untranslated_artwork(self):
        client = TMDBClient({"value": "test"})
        TMDBClient._language_codes_loaded = False
        TMDBClient._language_catalog = ProviderLanguageCatalog()
        with patch.object(
            client,
            "_request",
            side_effect=[[{"iso_639_1": "en"}], ["en-US"], {"name": "Example"}],
        ) as request:
            client.details("movie", "10", "en")
        params = request.call_args_list[2].kwargs["params"]
        self.assertEqual(params["language"], "en-US")
        self.assertEqual(params["include_image_language"], "en-US,en,null")

    def test_tmdb_fetches_all_locale_translations_in_one_request(self):
        client = TMDBClient({"value": "test"})
        payload = {
            "title": "Base",
            "translations": {
                "translations": [
                    {
                        "iso_639_1": "en",
                        "iso_3166_1": "US",
                        "data": {"title": "English"},
                    },
                    {
                        "iso_639_1": "ja",
                        "iso_3166_1": "JP",
                        "data": {"title": "Japanese"},
                    },
                ]
            },
        }

        def request(path, params=None):
            if path == "/movie/10":
                return payload
            return {
                "results": [
                    {
                        "id": "ja-video",
                        "site": "YouTube",
                        "key": "ja-video",
                        "iso_639_1": "ja",
                        "iso_3166_1": "JP",
                    }
                ]
            }

        with (
            patch.object(client, "_language_code", side_effect=lambda value: value),
            patch.object(client, "_request", side_effect=request) as provider_request,
        ):
            values = client.details_all_locales("movie", "10", ["en-US", "ja-JP"])

        self.assertEqual(provider_request.call_count, 2)
        self.assertEqual(values["en-US"]["title"], "English")
        self.assertEqual(values["ja-JP"]["title"], "Japanese")
        self.assertEqual(values["ja-JP"]["videos"]["results"][0]["iso_639_1"], "ja")
        self.assertIn(
            "translations",
            provider_request.call_args_list[0].kwargs["params"]["append_to_response"],
        )

    def test_tmdb_collection_details_fetches_documented_collection_resources(self):
        client = TMDBClient({"value": "test"})
        with (
            patch.object(client, "_language_code", side_effect=lambda value: value),
            patch.object(
                client,
                "_request",
                side_effect=[
                    {
                        "id": 10,
                        "name": "Base collection",
                        "parts": [{"id": 1}, {"id": 2}],
                    },
                    {
                        "translations": [
                            {
                                "iso_639_1": "ja",
                                "iso_3166_1": "JP",
                                "data": {"name": "日本語コレクション"},
                            }
                        ]
                    },
                    {
                        "posters": [{"file_path": "/poster.jpg"}],
                        "backdrops": [{"file_path": "/backdrop.jpg"}],
                    },
                ],
            ) as request,
        ):
            values = client.details_all_locales("collection", "10", ["en-US", "ja-JP"])

        self.assertEqual(
            [call.args[0] for call in request.call_args_list],
            ["/collection/10", "/collection/10/translations", "/collection/10/images"],
        )
        self.assertEqual(values["ja-JP"]["name"], "日本語コレクション")
        self.assertEqual(
            set(values["en-US"]["images"]),
            {"posters", "backdrops"},
        )
        self.assertNotIn(
            "append_to_response", request.call_args_list[0].kwargs["params"]
        )

    def test_tmdb_movie_normalization_records_collection_reference(self):
        client = TMDBClient({}, "api_key")
        value = client.normalize(
            "movie",
            "10",
            {
                "title": "Part One",
                "belongs_to_collection": {"id": 99, "name": "A Saga"},
            },
        )
        no_collection = client.normalize("movie", "11", {"title": "Standalone"})

        self.assertEqual(value["collectionRef"], {"id": "99", "name": "A Saga"})
        self.assertIsNone(no_collection["collectionRef"])

    def test_tmdb_collection_discovery_uses_provider_part_order(self):
        db, scanner = self._scanner_db()
        try:

            class Cache:
                @staticmethod
                def get_locales(provider, entity_type, provider_id):
                    return {"en": {"collectionRef": {"id": "10"}}}

            class Service:
                cache = Cache()

            class Client:
                @staticmethod
                def collection_details(provider_id, locale):
                    return {
                        "id": provider_id,
                        "name": "A Saga",
                        "parts": [{"id": 2}, {"id": 1}],
                    }

            discovered, total = scanner._discover_tmdb_collections(
                Service(),
                Client(),
                [("movie-1", "movie", "1"), ("movie-2", "movie", "2")],
                ["en"],
                lambda: False,
            )

            self.assertEqual(total, 1)
            self.assertEqual(discovered["10"]["members"], ["movie-2", "movie-1"])
            self.assertEqual(discovered["10"]["title"], "A Saga")
        finally:
            db.close()

    def test_tmdb_collection_discovery_backfills_legacy_movie_cache(self):
        db, scanner = self._scanner_db()
        try:

            class Cache:
                def __init__(self):
                    self.documents = {}

                def get_locales(self, provider, entity_type, provider_id):
                    return self.documents.get(provider_id, {})

            class Service:
                def __init__(self):
                    self.cache = Cache()
                    self.calls = []

                def fetch_locales(
                    self,
                    provider,
                    entity_type,
                    provider_id,
                    locales,
                    force=False,
                    project=True,
                ):
                    self.calls.append((provider_id, tuple(locales), force, project))
                    self.cache.documents[provider_id] = {
                        "en": {"collectionRef": {"id": "10"}}
                    }
                    return self.cache.documents[provider_id]

            class Client:
                @staticmethod
                def collection_details(provider_id, locale):
                    return {
                        "id": provider_id,
                        "name": "A Saga",
                        "parts": [{"id": 1}, {"id": 2}],
                    }

            service = Service()
            discovered, _total = scanner._discover_tmdb_collections(
                service,
                Client(),
                [("movie-1", "movie", "1"), ("movie-2", "movie", "2")],
                ["en", "ja"],
                lambda: False,
            )

            self.assertEqual({call[0] for call in service.calls}, {"1", "2"})
            self.assertTrue(all(call[2:] == (True, False) for call in service.calls))
            self.assertEqual(discovered["10"]["members"], ["movie-1", "movie-2"])
        finally:
            db.close()

    def test_collection_rebuild_preserves_tmdb_inventory_when_tmdb_fails(self):
        db, _scanner = self._scanner_db()
        try:
            db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path) VALUES('tmdb-old','collection-library','collection','tmdb-collection-10')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES('tmdb-old','tmdb','collection','10',0)"
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path) VALUES('tvdb-old','collection-library','collection','tvdb-list-20')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids VALUES('tvdb-old','tvdb','collection','20',1)"
            )

            store = MagicMock()
            store.db = db
            store.get.return_value = {
                "id": "collection-library",
                "name": "Collections",
            }
            store.sources.return_value = []
            scanner = LibraryScanner(store)

            class Tvdb:
                @staticmethod
                def lists(page):
                    return []

                @staticmethod
                def list_details(provider_id):
                    return {}

            class Service:
                cache = MagicMock()

                @staticmethod
                def client(provider):
                    if provider == "tvdb":
                        return Tvdb()
                    raise ProviderError("TMDB unavailable")

            class Ingest:
                @staticmethod
                def locales():
                    return ["en"]

            with (
                patch("app.providers.MetadataService", return_value=Service()),
                patch(
                    "app.metadata_services.MetadataIngestService", return_value=Ingest()
                ),
                patch("app.library_cleanup.cleanup_entities") as cleanup,
                patch.object(scanner, "_refresh_catalog_after_cleanup"),
            ):
                scanner.derive_collection("collection-library", "job-1")

            cleanup.assert_called_once_with(db, ["tvdb-old"])
            self.assertEqual(
                db.execute("SELECT id FROM library_entities WHERE id='tmdb-old'"),
                [("tmdb-old",)],
            )
            self.assertIn(
                "preserved TMDB inventory after provider failure",
                store.update_job.call_args.kwargs["message"],
            )
        finally:
            db.close()

    def test_collection_rebuild_persists_tmdb_collection_members(self):
        db, _scanner = self._scanner_db()
        try:
            for entity_id, provider_id in (("movie-1", "1"), ("movie-2", "2")):
                db.execute(
                    "INSERT INTO library_entities(id,library_id,entity_type,relative_path) VALUES(?,?,?,?)",
                    (entity_id, "movie-library", "movie", f"{entity_id}.mkv"),
                )
                db.execute(
                    "INSERT INTO entity_provider_ids VALUES(?,?,?,?,0)",
                    (entity_id, "tmdb", "movie", provider_id),
                )

            store = MagicMock()
            store.db = db
            store.get.return_value = {
                "id": "collection-library",
                "name": "Collections",
            }
            store.sources.return_value = ["movie-library"]
            scanner = LibraryScanner(store)

            class Cache:
                @staticmethod
                def get_locales(provider, entity_type, provider_id):
                    return {"en": {"collectionRef": {"id": "10"}}}

                @staticmethod
                def put(*args):
                    return None

            class Tvdb:
                @staticmethod
                def lists(page):
                    return []

                @staticmethod
                def list_details(provider_id):
                    return {}

            class Tmdb:
                @staticmethod
                def collection_details(provider_id, locale):
                    return {
                        "id": provider_id,
                        "name": "A Saga",
                        "parts": [{"id": 2}, {"id": 1}],
                    }

            class Service:
                def __init__(self):
                    self.cache = Cache()

                @staticmethod
                def client(provider):
                    return Tvdb() if provider == "tvdb" else Tmdb()

            class Ingest:
                @staticmethod
                def locales():
                    return ["en"]

                @staticmethod
                def ingest_locales(*args, **kwargs):
                    return {"en": {"title": "A Saga"}}

            with (
                patch("app.providers.MetadataService", return_value=Service()),
                patch(
                    "app.metadata_services.MetadataIngestService", return_value=Ingest()
                ),
                patch.object(scanner, "_refresh_catalog_after_cleanup"),
            ):
                scanner.derive_collection("collection-library", "job-1")

            collection = db.execute(
                "SELECT id FROM library_entities WHERE library_id='collection-library' AND entity_type='collection'"
            )
            self.assertEqual(len(collection), 1)
            collection_id = collection[0][0]
            self.assertEqual(
                db.execute(
                    "SELECT provider,identifier_type,provider_id FROM entity_provider_ids WHERE entity_id=?",
                    (collection_id,),
                ),
                [("tmdb", "collection", "10")],
            )
            self.assertEqual(
                db.execute(
                    "SELECT source_entity_id,position FROM collection_members WHERE collection_entity_id=? ORDER BY position",
                    (collection_id,),
                ),
                [("movie-2", 0), ("movie-1", 1)],
            )
        finally:
            db.close()

    def test_tmdb_tv_details_requests_all_configured_video_languages(self):
        client = TMDBClient({"value": "test"})
        with (
            patch.object(client, "_language_code", side_effect=lambda value: value),
            patch.object(client, "_request", return_value={}) as provider_request,
        ):
            client.details_all_locales("series", "10", ["en-US", "ja-JP"])

        params = provider_request.call_args.kwargs["params"]
        self.assertEqual(params["include_video_language"], "en,ja")

    def test_tmdb_missing_season_or_episode_layout_is_an_empty_result(self):
        client = TMDBClient({"value": "test"})

        for entity_type, provider_id in (
            ("season", "10:2"),
            ("episode", "10:2:1"),
        ):
            with (
                self.subTest(entity_type=entity_type),
                patch.object(client, "_language_code", side_effect=lambda value: value),
                patch.object(
                    client,
                    "_request",
                    side_effect=ProviderNotFoundError("provider resource not found"),
                ),
            ):
                self.assertEqual(
                    client.details_all_locales(
                        entity_type, provider_id, ["en-US", "ja-JP"]
                    ),
                    {"en-US": {}, "ja-JP": {}},
                )

    def test_tmdb_missing_series_remains_a_provider_failure(self):
        client = TMDBClient({"value": "test"})

        with (
            patch.object(client, "_language_code", return_value="en-US"),
            patch.object(
                client,
                "_request",
                side_effect=ProviderNotFoundError("provider resource not found"),
            ),
            self.assertRaises(ProviderNotFoundError),
        ):
            client.details_all_locales("series", "10", ["en-US"])

    def test_provider_language_catalogs_pass_unknown_locale_through(self):
        tvdb = TVDBClient({"apiKey": "test"})
        TVDBClient._language_codes_loaded = False
        TVDBClient._language_catalog = ProviderLanguageCatalog()
        with patch.object(tvdb, "_request", return_value={"data": []}):
            self.assertEqual(tvdb._language_code("xx-YY"), "xx-YY")

        tmdb = TMDBClient({"value": "test"})
        TMDBClient._language_codes_loaded = False
        TMDBClient._language_catalog = ProviderLanguageCatalog()
        with patch.object(tmdb, "_request", side_effect=[[], []]):
            self.assertEqual(tmdb._language_code("xx-YY"), "xx-YY")

    def test_provider_language_catalog_failures_pass_requested_locale_through(self):
        tvdb = TVDBClient({"apiKey": "test"})
        TVDBClient._language_codes_loaded = False
        TVDBClient._language_catalog = ProviderLanguageCatalog()
        with patch.object(
            tvdb, "_request", side_effect=ProviderError("catalog unavailable")
        ):
            self.assertEqual(tvdb._language_code("ga-IE"), "ga-IE")

        tmdb = TMDBClient({"value": "test"})
        TMDBClient._language_codes_loaded = False
        TMDBClient._language_catalog = ProviderLanguageCatalog()
        with patch.object(
            tmdb, "_request", side_effect=ProviderError("catalog unavailable")
        ):
            self.assertEqual(tmdb._language_code("ga-IE"), "ga-IE")

    def test_tvdb_null_short_codes_map_iso_and_regional_languages_bidirectionally(self):
        client = TVDBClient({"apiKey": "test"})
        TVDBClient._language_codes_loaded = False
        TVDBClient._language_catalog = ProviderLanguageCatalog()
        values = [
            {"id": "eng", "name": "English", "shortCode": None},
            {"id": "jpn", "name": "Japanese", "shortCode": None},
            {"id": "por", "name": "Portuguese - Portugal", "shortCode": None},
            {"id": "pt", "name": "Portuguese - Brazil", "shortCode": None},
            {"id": "zho", "name": "Chinese - China", "shortCode": None},
            {"id": "zhtw", "name": "Chinese - Taiwan", "shortCode": None},
            {"id": "yue", "name": "Chinese - Cantonese", "shortCode": None},
        ]
        with patch.object(client, "_request", return_value={"data": values}):
            self.assertEqual(client._language_code("en"), "eng")
        self.assertEqual(client._language_code("ja"), "jpn")
        self.assertEqual(client._language_code("pt-PT"), "por")
        self.assertEqual(client._language_code("pt-BR"), "pt")
        self.assertEqual(client._language_code("zh-CN"), "zho")
        self.assertEqual(client._language_code("zh-TW"), "zhtw")
        self.assertEqual(client._language_code_for_artwork("jpn"), "ja")
        self.assertEqual(client._language_code_for_artwork("zhtw"), "zh-TW")
        self.assertEqual(client._language_code_for_artwork("yue"), "yue")

    def test_tvdb_numeric_artwork_catalog_maps_posters_and_languages(self):
        client = TVDBClient({"apiKey": "test"})
        TVDBClient._language_codes_loaded = False
        TVDBClient._language_catalog = ProviderLanguageCatalog()
        TVDBClient._artwork_types_loaded = False
        TVDBClient._artwork_types = {}

        def request(path, params=None):
            if path == "/artwork/types":
                return {
                    "data": [
                        {
                            "id": 2,
                            "name": "Poster",
                            "recordType": "series",
                            "slug": "posters",
                        },
                        {
                            "id": 7,
                            "name": "Poster",
                            "recordType": "season",
                            "slug": "posters",
                        },
                    ]
                }
            if path == "/languages":
                return {
                    "data": [
                        {"id": "eng", "name": "English", "shortCode": None},
                        {"id": "jpn", "name": "Japanese", "shortCode": None},
                    ]
                }
            raise AssertionError(path)

        with patch.object(client, "_request", side_effect=request):
            value = client.normalize(
                "series",
                "1",
                {
                    "data": {
                        "name": "Example",
                        "artworks": [
                            {
                                "type": 2,
                                "language": "eng",
                                "image": "english",
                                "score": 1,
                            },
                            {
                                "type": 2,
                                "language": "jpn",
                                "image": "japanese",
                                "score": 1,
                            },
                            {
                                "type": 7,
                                "language": "jpn",
                                "image": "season",
                                "score": 100,
                            },
                        ],
                    }
                },
            )
        self.assertEqual(
            [
                (image["language"], image["providerLanguage"], image["sourceType"])
                for image in value["images"]
            ],
            [("en", "eng", "2"), ("ja", "jpn", "2")],
        )
        self.assertEqual(value["extraImages"][0]["url"], "season")
        self.assertEqual(choose_image(value["images"], "en", PRIMARY)["url"], "english")
        self.assertEqual(
            choose_image(value["images"], "ja", PRIMARY)["url"], "japanese"
        )

    def test_provider_artwork_uses_canonical_categories(self):
        tmdb = TMDBClient({}, "api_key").normalize(
            "episode",
            "10:1:2",
            {
                "name": "Episode",
                "images": {
                    "stills": [{"file_path": "/still.jpg"}],
                    "backdrops": [{"file_path": "/backdrop.jpg"}],
                    "logos": [{"file_path": "/logo.png"}],
                },
            },
        )
        self.assertEqual(
            {value["type"] for value in tmdb["images"]}, {PRIMARY, "Backdrop", "Logo"}
        )
        tvdb, extras = _tvdb_images(
            "episode",
            {
                "artworks": [
                    {"type": "banner", "image": "banner"},
                    {"type": "episode still", "image": "still"},
                    {"type": "unknown", "image": "other", "width": 100, "height": 100},
                ]
            },
        )
        self.assertEqual({value["type"] for value in tvdb}, {BANNER, PRIMARY})
        self.assertEqual(extras[0]["sourceType"], "unknown")

        season, season_extras = _tvdb_images(
            "season",
            {
                "artworks": [
                    {"type": "episode still", "image": "still"},
                    {"type": "background", "image": "backdrop"},
                ]
            },
        )
        self.assertEqual({value["type"] for value in season}, {"Backdrop"})
        self.assertEqual(season_extras[0]["sourceType"], "episode still")

        season_with_poster, _ = _tvdb_images(
            "season", {"artworks": [{"type": "poster", "image": "poster"}]}
        )
        self.assertEqual({value["type"] for value in season_with_poster}, {PRIMARY})

        tmdb_season = TMDBClient({}, "api_key").normalize(
            "season",
            "10:1",
            {
                "name": "Season",
                "images": {
                    "stills": [{"file_path": "/still.jpg"}],
                    "backdrops": [{"file_path": "/backdrop.jpg"}],
                },
            },
        )
        self.assertEqual(
            {value["type"] for value in tmdb_season["images"]}, {"Backdrop"}
        )
        tmdb_episode = TMDBClient({}, "api_key").normalize(
            "episode", "10:1:2", {"name": "Episode", "still_path": "/still.jpg"}
        )
        self.assertEqual({value["type"] for value in tmdb_episode["images"]}, {PRIMARY})

    def test_primary_provider_flags_follow_entity_type(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, match_status TEXT DEFAULT 'unresolved', match_confidence REAL, match_method TEXT, updated_at TEXT)"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER)"
        )
        store = LibraryStore.__new__(LibraryStore)
        store.db = db
        scanner = LibraryScanner(store)
        for entity_id, entity_type in (
            ("series-1", "series"),
            ("movie-1", "movie"),
            ("season-1", "season"),
        ):
            db.execute(
                "INSERT INTO library_entities(id,entity_type) VALUES(?,?)",
                (entity_id, entity_type),
            )
        scanner._ids(
            "series-1",
            [("tmdb", "series", "tmdb-series"), ("tvdb", "series", "tvdb-series")],
        )
        scanner._ids(
            "movie-1",
            [("tvdb", "movie", "tvdb-movie"), ("tmdb", "movie", "tmdb-movie")],
        )
        scanner._ids(
            "season-1",
            [("tmdb", "season", "tmdb-season"), ("tvdb", "season", "tvdb-season")],
        )
        self.assertEqual(
            db.execute(
                "SELECT provider,is_primary FROM entity_provider_ids WHERE entity_id='series-1' ORDER BY provider"
            ),
            [("tmdb", 0), ("tvdb", 1)],
        )
        self.assertEqual(
            db.execute(
                "SELECT provider,is_primary FROM entity_provider_ids WHERE entity_id='movie-1' ORDER BY provider"
            ),
            [("tmdb", 1), ("tvdb", 0)],
        )
        self.assertEqual(
            db.execute(
                "SELECT provider,is_primary FROM entity_provider_ids WHERE entity_id='season-1' ORDER BY provider"
            ),
            [("tmdb", 0), ("tvdb", 1)],
        )
        db.close()

    def test_tvdb_season_details_attach_exact_episode_ids(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, parent_id TEXT, season_number INTEGER, episode_number INTEGER, relative_path TEXT, match_status TEXT DEFAULT 'unresolved', match_confidence REAL, match_method TEXT, updated_at TEXT)"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER)"
        )
        store = LibraryStore.__new__(LibraryStore)
        store.db = db
        scanner = LibraryScanner(store)
        db.execute(
            "INSERT INTO library_entities(id,entity_type,relative_path) VALUES('series-1','series','Example')"
        )
        db.execute(
            "INSERT INTO library_entities(id,entity_type,parent_id,season_number,relative_path) VALUES('season-1','season','series-1',1,'Season 1')"
        )
        db.execute(
            "INSERT INTO library_entities(id,entity_type,parent_id,season_number,episode_number,relative_path) VALUES('episode-1','episode','season-1',1,2,'Episode 2')"
        )
        scanner._ids(
            "season-1",
            [("tvdb", "season", "season-tvdb-1"), ("tmdb", "season", "series-tmdb:1")],
        )

        class FakeService:
            def fetch(self, provider, entity_type, provider_id, locale, force=False):
                self.called = (provider, entity_type, provider_id, locale, force)
                return {
                    "provider": "tvdb",
                    "providerId": provider_id,
                    "children": [
                        {
                            "type": "episode",
                            "season": 1,
                            "episode": 2,
                            "id": "episode-tvdb-2",
                        }
                    ],
                    "ids": [],
                    "images": [],
                }

        scanner._derive_tvdb_episode_ids("series-1", FakeService())
        self.assertEqual(
            db.execute(
                "SELECT provider,provider_id,is_primary FROM entity_provider_ids WHERE entity_id='episode-1'"
            ),
            [("tvdb", "episode-tvdb-2", 1)],
        )
        db.close()

    def test_tvdb_children_preserve_specials_season_zero(self):
        self.assertEqual(
            _tvdb_children(
                {
                    "seasons": [{"seasonNumber": 0, "number": 99, "id": 123}],
                    "episodes": [{"seasonNumber": 0, "number": 1, "id": 456}],
                }
            ),
            [
                {"type": "season", "season": 0, "id": "123"},
                {"type": "episode", "season": 0, "episode": 1, "id": "456"},
            ],
        )

    def test_tvdb_series_hierarchy_follows_pagination(self):
        client = TVDBClient({"apiKey": "test"})
        responses = [
            {
                "data": {
                    "seasons": [{"id": 1, "number": 0, "type": {"type": "official"}}]
                },
                "links": {},
            },
            {
                "data": {"episodes": [{"id": 10, "seasonNumber": 0, "number": 12345}]},
                "links": {"next": 1},
            },
            {
                "data": {"episodes": [{"id": 11, "seasonNumber": 101, "number": 289}]},
                "links": {"next": None},
            },
        ]
        with patch.object(client, "_request", side_effect=responses) as request:
            value = client.series_hierarchy("series-1")
        self.assertEqual([item["id"] for item in value["episodes"]], [10, 11])
        self.assertEqual(request.call_args_list[1].kwargs["params"], {"page": 0})
        self.assertEqual(request.call_args_list[2].kwargs["params"], {"page": 1})

    def test_tvdb_series_aggregation_fetches_series_in_requested_locale(self):
        class FakeClient:
            @staticmethod
            def series_hierarchy(provider_id):
                return {"extended": {"data": {"seasons": []}}, "episodes": []}

        service = MetadataService.__new__(MetadataService)
        service.cache = MagicMock()
        service.cache.get.return_value = {"title": "Legacy default-language title"}
        service.client = MagicMock(return_value=FakeClient())
        service.fetch = MagicMock(return_value={"title": "English title", "images": []})

        records = service.aggregate_series("tvdb", "series-1", "en")

        self.assertEqual(records["series"]["title"], "English title")
        service.fetch.assert_called_once_with(
            "tvdb", "series", "series-1", "en", force=True
        )

    def test_tvdb_series_aggregation_maps_children_without_fetching_metadata(self):
        class FakeClient:
            @staticmethod
            def series_hierarchy(provider_id):
                return {
                    "extended": {
                        "data": {
                            "seasons": [{"id": 2, "number": 1, "type": "official"}]
                        }
                    },
                    "episodes": [{"id": 3, "seasonNumber": 1, "number": 4}],
                }

            @staticmethod
            def normalize(entity_type, provider_id, payload):
                return {"title": "Default hierarchy title", "providerId": provider_id}

        service = MetadataService.__new__(MetadataService)
        service.cache = MagicMock()
        service.cache.get.return_value = {"title": "Legacy default-language title"}
        service.client = MagicMock(return_value=FakeClient())
        service.fetch = MagicMock(return_value={"title": "English title", "images": []})

        records = service.aggregate_series("tvdb", "series-1", "en")

        self.assertEqual(records["seasons"][0]["providerId"], "2")
        self.assertEqual(records["episodes"][0]["providerId"], "3")
        service.fetch.assert_called_once_with(
            "tvdb", "series", "series-1", "en", force=True
        )

    def test_series_aggregation_maps_children_without_name_resolution(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, parent_id TEXT, season_number INTEGER, episode_number INTEGER, relative_path TEXT, match_status TEXT DEFAULT 'unresolved', match_confidence REAL, match_method TEXT, updated_at TEXT)"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER)"
        )
        store = LibraryStore.__new__(LibraryStore)
        store.db = db
        scanner = LibraryScanner(store)
        db.execute(
            "INSERT INTO library_entities(id,entity_type) VALUES('series-1','series')"
        )
        db.execute(
            "INSERT INTO library_entities(id,entity_type,parent_id,season_number,relative_path) VALUES('season-0','season','series-1',0,'Specials')"
        )
        db.execute(
            "INSERT INTO library_entities(id,entity_type,parent_id,season_number,episode_number,relative_path) VALUES('episode-1','episode','season-0',0,12345,'S00E12345')"
        )
        scanner._ids(
            "series-1",
            [("tvdb", "series", "tvdb-series"), ("tmdb", "series", "tmdb-series")],
        )

        class FakeService:
            def __init__(self):
                self.resolve_called = False

            @staticmethod
            def aggregate_series(provider, provider_id, locale):
                if provider == "tvdb":
                    return {
                        "seasons": [
                            {
                                "providerId": "tvdb-season-0",
                                "seasonNumber": 0,
                                "ids": [],
                                "children": [],
                                "images": [],
                            }
                        ],
                        "episodes": [
                            {
                                "providerId": "tvdb-episode-12345",
                                "seasonNumber": 0,
                                "episodeNumber": 12345,
                                "ids": [],
                                "children": [],
                                "images": [],
                            }
                        ],
                    }
                return {
                    "seasons": [
                        {
                            "providerId": "tmdb-series:0",
                            "seasonNumber": 0,
                            "ids": [],
                            "children": [],
                            "images": [],
                        }
                    ],
                    "episodes": [
                        {
                            "providerId": "tmdb-series:0:12345",
                            "seasonNumber": 0,
                            "episodeNumber": 12345,
                            "ids": [],
                            "children": [],
                            "images": [],
                        }
                    ],
                }

            def resolve_inventory_entity(self, *args, **kwargs):
                self.resolve_called = True
                raise AssertionError("child names must not be resolved")

        service = FakeService()
        scanner._aggregate_series_children("series-1", service)
        self.assertFalse(service.resolve_called)
        self.assertEqual(
            db.execute(
                "SELECT provider,provider_id,is_primary FROM entity_provider_ids WHERE entity_id='season-0' ORDER BY provider"
            ),
            [("tmdb", "tmdb-series:0", 0), ("tvdb", "tvdb-season-0", 1)],
        )
        self.assertEqual(
            db.execute(
                "SELECT provider,provider_id,is_primary FROM entity_provider_ids WHERE entity_id='episode-1' ORDER BY provider"
            ),
            [("tmdb", "tmdb-series:0:12345", 0), ("tvdb", "tvdb-episode-12345", 1)],
        )
        db.close()

    def test_provider_child_ids_attach_specials_season_zero(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, parent_id TEXT, season_number INTEGER, episode_number INTEGER, relative_path TEXT, match_status TEXT DEFAULT 'unresolved', match_confidence REAL, match_method TEXT, updated_at TEXT)"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER)"
        )
        store = LibraryStore.__new__(LibraryStore)
        store.db = db
        scanner = LibraryScanner(store)
        db.execute(
            "INSERT INTO library_entities(id,entity_type) VALUES('series-1','series')"
        )
        db.execute(
            "INSERT INTO library_entities(id,entity_type,parent_id,season_number,relative_path) VALUES('season-0','season','series-1',0,'Specials')"
        )
        scanner._derive_provider_child_ids(
            "series-1",
            {
                "provider": "tvdb",
                "children": [{"type": "season", "season": 0, "id": "season-tvdb-0"}],
            },
        )
        self.assertEqual(
            db.execute(
                "SELECT provider,provider_id FROM entity_provider_ids WHERE entity_id='season-0'"
            ),
            [("tvdb", "season-tvdb-0")],
        )
        db.close()

    def test_tvdb_episode_resolution_missing_id_leaves_episode_unresolved(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, parent_id TEXT, season_number INTEGER, episode_number INTEGER, relative_path TEXT, match_status TEXT DEFAULT 'unresolved', match_confidence REAL, match_method TEXT, updated_at TEXT)"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER)"
        )
        store = LibraryStore.__new__(LibraryStore)
        store.db = db
        scanner = LibraryScanner(store)
        db.execute(
            "INSERT INTO library_entities(id,entity_type,relative_path) VALUES('series-1','series','Example')"
        )
        db.execute(
            "INSERT INTO library_entities(id,entity_type,parent_id,season_number,relative_path) VALUES('season-1','season','series-1',1,'Season 1')"
        )
        db.execute(
            "INSERT INTO library_entities(id,entity_type,parent_id,season_number,episode_number,relative_path) VALUES('episode-1','episode','season-1',1,2,'Episode 2')"
        )
        scanner._ids("episode-1", [("tmdb", "episode", "tmdb-series:1:2")])
        scanner._ids("season-1", [("tvdb", "season", "season-tvdb-1")])
        scanner._derive_tvdb_episode_ids(
            "series-1",
            type(
                "FakeService",
                (),
                {
                    "fetch": lambda *_args, **_kwargs: {
                        "children": [],
                        "ids": [],
                        "images": [],
                    }
                },
            )(),
        )
        self.assertEqual(
            db.execute(
                "SELECT provider_id FROM entity_provider_ids WHERE entity_id='episode-1'"
            ),
            [],
        )
        db.close()

    def test_detail_payload_orders_and_labels_tvdb_as_series_primary(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        db.execute(
            "CREATE TABLE library_entities (id TEXT PRIMARY KEY, entity_type TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE entity_provider_ids (entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER)"
        )
        db.execute(
            "INSERT INTO library_entities(id,entity_type) VALUES('series-1','series')"
        )
        db.execute(
            "INSERT INTO entity_provider_ids(entity_id,provider,identifier_type,provider_id,is_primary) VALUES('series-1','tmdb','series','217512',1)"
        )
        db.execute(
            "INSERT INTO entity_provider_ids(entity_id,provider,identifier_type,provider_id,is_primary) VALUES('series-1','tvdb','series','429055',1)"
        )
        original = library_routes.store.db
        library_routes.store.db = db
        try:
            value = library_routes._entity_ids("series-1")
        finally:
            library_routes.store.db = original
            db.close()
        self.assertEqual(
            value[0],
            {
                "provider": "tvdb",
                "type": "series",
                "id": "429055",
                "primary": True,
                "role": "primary",
            },
        )
        self.assertEqual(value[1]["role"], "secondary")

    def test_primary_provider_is_required_but_secondary_provider_is_optional(self):
        service = MetadataService.__new__(MetadataService)
        service.fetch = lambda provider, entity_type, provider_id, locale, force=False: {
            "provider": provider,
            "providerId": provider_id,
            "title": "Example",
            "ids": [{"provider": "tmdb", "id": "secondary-from-tvdb"}],
        }

        class PrimaryOnlyClient:
            def __init__(self, provider):
                self.provider = provider
                self.searches = []

            def search(self, entity_type, query, *args):
                self.searches.append((entity_type, query, args))
                if self.provider != "tvdb":
                    raise ProviderError("primary provider unavailable")
                return [{"providerId": "primary-1", "title": "Example", "year": "2020"}]

        clients = {}

        def client(provider):
            clients[provider] = PrimaryOnlyClient(provider)
            return clients[provider]

        service.client = client
        series = service.resolve_inventory_entity("series", "Example", "2020")
        self.assertEqual(
            series["providerIds"],
            [
                {"provider": "tvdb", "id": "primary-1"},
                {"provider": "tmdb", "id": "secondary-from-tvdb"},
            ],
        )

        with self.assertRaises(ProviderError):
            service.resolve_inventory_entity("movie", "Example", "2020")

    def test_movie_secondary_ids_come_from_tmdb_external_ids_without_tvdb_search(self):
        service = MetadataService.__new__(MetadataService)

        class FakeClient:
            def __init__(self, provider):
                self.provider = provider

            def search(self, entity_type, query, *args):
                if self.provider != "tmdb":
                    raise AssertionError("secondary provider must not be searched")
                return [{"providerId": "movie-1", "title": "Example", "year": "2020"}]

        service.client = FakeClient
        service.fetch = lambda provider, entity_type, provider_id, locale, force=False: {
            "provider": "tmdb",
            "providerId": provider_id,
            "title": "Example",
            "ids": [
                {"provider": "tvdb", "id": "tvdb-from-tmdb"},
                {"provider": "imdb", "id": "tt-from-tmdb"},
            ],
        }

        result = service.resolve_inventory_entity("movie", "Example", "2020")

        self.assertEqual(
            result["providerIds"],
            [
                {"provider": "tmdb", "id": "movie-1"},
                {"provider": "tvdb", "id": "tvdb-from-tmdb"},
                {"provider": "imdb", "id": "tt-from-tmdb"},
            ],
        )


class LibraryRenameTest(unittest.TestCase):
    def setUp(self):
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        self.db.execute(
            "CREATE TABLE libraries (id TEXT PRIMARY KEY, name TEXT, type TEXT, sort_order INTEGER, directory TEXT, watch_enabled INTEGER, scan_interval_minutes INTEGER, scan_state TEXT, scan_error TEXT, last_scan_started_at TEXT, last_scan_finished_at TEXT, created_at TEXT, updated_at TEXT)"
        )
        self.db.execute(
            "CREATE TABLE library_sources (library_id TEXT, source_library_id TEXT)"
        )
        self.db.execute(
            "INSERT INTO libraries VALUES('library-1','Movies','movies',0,'C:/media/movies',1,1440,'ready',NULL,NULL,NULL,'before','before')"
        )
        self.db.execute(
            "INSERT INTO libraries VALUES('library-2','TV','tv_series',-1,'C:/media/tv',0,720,'ready',NULL,NULL,NULL,'before','before')"
        )
        self.store = LibraryStore.__new__(LibraryStore)
        self.store.db = self.db

    def tearDown(self):
        self.db.close()

    def test_name_only_patch_renames_library_without_scanning(self):
        with (
            patch.object(library_routes, "store", self.store),
            patch.object(
                library_routes.scheduler, "refresh_library_definition"
            ) as refresh_definition,
            patch.object(library_routes.runtime, "enqueue") as enqueue,
            patch.object(
                library_routes.runtime, "refresh_watchers"
            ) as refresh_watchers,
        ):
            result = library_routes._update_library_sync(
                "library-1", {"name": "  Films  "}
            )

        self.assertEqual(result["name"], "Films")
        self.assertEqual(result["directory"], "C:/media/movies")
        self.assertTrue(result["watchEnabled"])
        self.assertEqual(result["scanIntervalMinutes"], 1440)
        refresh_definition.assert_called_once()
        self.assertEqual(refresh_definition.call_args.args[0]["name"], "Films")
        enqueue.assert_not_called()
        refresh_watchers.assert_not_called()

    def test_blank_and_duplicate_library_names_are_rejected(self):
        for name in ("  ", "tv"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.update("library-1", {"name": name})

        self.assertEqual(self.store.get("library-1")["name"], "Movies")


class LibraryJobControlTest(unittest.TestCase):
    def setUp(self):
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        self.db.execute(
            "CREATE TABLE libraries (id TEXT PRIMARY KEY, name TEXT, type TEXT, directory TEXT, watch_enabled INTEGER, scan_interval_minutes INTEGER, scan_state TEXT, scan_error TEXT, last_scan_started_at TEXT, last_scan_finished_at TEXT, created_at TEXT, updated_at TEXT)"
        )
        self.db.execute(
            "CREATE TABLE library_jobs (id TEXT PRIMARY KEY, library_id TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued', progress_current INTEGER NOT NULL DEFAULT 0, progress_total INTEGER NOT NULL DEFAULT 0, message TEXT, error TEXT, error_details TEXT, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT)"
        )
        self.db.execute(
            "INSERT INTO libraries VALUES('library-1','Library','movies','C:/tmp',1,1440,'ready',NULL,NULL,NULL,'before','before')"
        )
        store = LibraryStore.__new__(LibraryStore)
        store.db = self.db
        self.runtime = LibraryRuntime.__new__(LibraryRuntime)
        self.runtime.store = store
        self.runtime.condition = threading.Condition()
        self.runtime._active_lock = threading.RLock()
        self.runtime._cancel_events = {}
        self.runtime._active_jobs = set()
        self.runtime._reconcile_due = {}
        self.runtime._reconcile_targets = {}
        self.runtime._job_targets = {}
        self.runtime._job_force_metadata = {}
        self.runtime._root_locks = {}
        self.runtime._root_locks_guard = threading.RLock()
        self.runtime._job_target_revisions = {}
        self.runtime._reconcile_state_lock = threading.RLock()
        self.runtime._reconcile_target_cache = {}
        self.runtime._reconcile_cache_loaded = set()
        self.runtime._reconcile_pending = {}
        self.runtime._reconcile_table_available = None
        self.runtime._reconcile_last_flush = 0.0

    def tearDown(self):
        self.db.close()

    def test_scan_and_reconcile_use_independent_library_lanes(self):
        scan = self.runtime.enqueue("library-1", "scan")
        reconcile = self.runtime.enqueue("library-1", "reconcile")

        self.assertNotEqual(scan["id"], reconcile["id"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_jobs")[0][0], 2)

    def test_reconcile_waits_behind_full_inventory_without_starting_a_worker(self):
        scan = self.runtime.enqueue("library-1", "scan")
        reconcile = self.runtime.enqueue("library-1", "reconcile")
        self.db.execute(
            "UPDATE library_jobs SET created_at='before' WHERE id=?", (scan["id"],)
        )

        self.assertEqual(
            self.runtime._next_queued_job(),
            (scan["id"], "library-1", "scan"),
        )

        self.db.execute(
            "UPDATE library_jobs SET state='running' WHERE id=?", (scan["id"],)
        )
        self.assertIsNone(self.runtime._next_queued_job())

        self.db.execute(
            "UPDATE library_jobs SET state='completed' WHERE id=?", (scan["id"],)
        )
        self.assertEqual(
            self.runtime._next_queued_job(),
            (reconcile["id"], "library-1", "reconcile"),
        )

    def test_queued_library_task_can_be_terminated(self):
        job = self.runtime.enqueue("library-1", "scan")

        terminated = self.runtime.terminate(job["id"])

        self.assertEqual(terminated["state"], "terminated")
        self.assertIsNotNone(terminated["finishedAt"])

    def test_deleted_library_cannot_enqueue_reconcile_job(self):
        self.db.execute("DELETE FROM libraries WHERE id='library-1'")

        self.assertIsNone(self.runtime.enqueue("library-1", "reconcile"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_jobs")[0][0], 0)

    def test_restart_requeues_newest_active_job_and_resets_transient_state(self):
        running = self.runtime.enqueue("library-1", "scan")
        queued = self.runtime.enqueue("library-1", "reconcile")
        self.assertNotEqual(running["id"], queued["id"])
        self.db.execute(
            "UPDATE library_jobs SET state='running',progress_current=4,progress_total=10,started_at='before',finished_at='old',message='Working' WHERE id=?",
            (running["id"],),
        )

        self.runtime._recover_active_jobs()

        self.assertEqual(
            self.db.execute(
                "SELECT state FROM library_jobs WHERE id=?", (running["id"],)
            )[0][0],
            "queued",
        )
        self.assertEqual(
            self.db.execute(
                "SELECT progress_current,progress_total,started_at,finished_at,message FROM library_jobs WHERE id=?",
                (running["id"],),
            )[0],
            (0, 0, None, None, "Queued again after Orchestrator restart"),
        )
        self.assertEqual(
            self.db.execute("SELECT scan_state FROM libraries WHERE id='library-1'")[0][
                0
            ],
            "idle",
        )
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM library_jobs WHERE id=?", (queued["id"],)
            )[0][0],
            "queued",
        )

    def test_restart_terminates_explicitly_terminating_jobs(self):
        job = self.runtime.enqueue("library-1", "scan")
        self.db.execute(
            "UPDATE library_jobs SET state='terminating',message='Termination requested' WHERE id=?",
            (job["id"],),
        )

        self.runtime._recover_active_jobs()

        state, message = self.db.execute(
            "SELECT state,message FROM library_jobs WHERE id=?", (job["id"],)
        )[0]
        self.assertEqual(state, "terminated")
        self.assertEqual(message, "Terminated during Orchestrator restart")

    def test_restart_keeps_only_newest_non_terminating_duplicate(self):
        oldest = self.runtime.enqueue("library-1", "scan")
        self.db.execute(
            "UPDATE library_jobs SET created_at='2020-01-01' WHERE id=?",
            (oldest["id"],),
        )
        newest = self.runtime.store.create_job("library-1", "scan")
        self.db.execute(
            "UPDATE library_jobs SET state='running' WHERE id=?", (newest["id"],)
        )

        self.runtime._recover_active_jobs()

        self.assertEqual(
            self.db.execute(
                "SELECT state FROM library_jobs WHERE id=?", (newest["id"],)
            )[0][0],
            "queued",
        )
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM library_jobs WHERE id=?", (oldest["id"],)
            )[0][0],
            "terminated",
        )

    def test_requeued_job_executes_using_the_same_job_id(self):
        job = self.runtime.enqueue("library-1", "scan")
        self.runtime._recover_active_jobs()
        self.runtime._cancel_events[job["id"]] = threading.Event()

        with patch("app.library.LibraryScanner.scan") as scan:
            self.runtime._execute_job(job["id"], "library-1", "scan")

        scan.assert_called_once_with(
            "library-1", job["id"], unittest.mock.ANY, targets=None
        )

    def test_forced_metadata_scan_propagates_to_the_scanner(self):
        job = self.runtime.enqueue("library-1", "scan", force_metadata=True)
        self.runtime._cancel_events[job["id"]] = threading.Event()

        with patch("app.library.LibraryScanner.scan") as scan:
            self.runtime._execute_job(job["id"], "library-1", "scan")

        scan.assert_called_once_with(
            "library-1",
            job["id"],
            unittest.mock.ANY,
            targets=None,
            force_metadata=True,
        )

    def test_forced_targeted_reconcile_propagates_to_the_scanner(self):
        job = self.runtime.enqueue(
            "library-1",
            "reconcile",
            targets={"Show"},
            force_metadata=True,
        )
        self.runtime._cancel_events[job["id"]] = threading.Event()

        with patch("app.library.LibraryScanner.scan") as scan:
            self.runtime._execute_job(job["id"], "library-1", "reconcile")

        scan.assert_called_once_with(
            "library-1",
            job["id"],
            unittest.mock.ANY,
            targets={"Show"},
            force_metadata=True,
        )

    def test_explicit_reconcile_targets_are_merged_for_an_existing_job(self):
        first = self.runtime.enqueue("library-1", "reconcile", targets={"Show"})
        second = self.runtime.enqueue(
            "library-1", "reconcile", targets={"Other"}, force_metadata=True
        )

        self.assertEqual(first["id"], second["id"])
        self.assertEqual(self.runtime._job_targets[first["id"]], {"Show", "Other"})

    def test_watcher_reconcile_scopes_move_to_top_level_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute(
                "UPDATE libraries SET directory=? WHERE id='library-1'", (str(root),)
            )

            self.runtime.request_reconcile(
                "library-1",
                str(root / "Original" / "Season 1" / "Episode.mkv"),
                str(root / "Renamed" / "Season 1" / "Episode.mkv"),
            )

            self.assertEqual(
                self.runtime._reconcile_targets["library-1"],
                {"Original", "Renamed"},
            )
            self.assertIn("library-1", self.runtime._reconcile_due)

    def test_watcher_reconcile_ignores_paths_outside_library_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute(
                "UPDATE libraries SET directory=? WHERE id='library-1'", (str(root),)
            )

            self.runtime.request_reconcile(
                "library-1", str(root / ".." / "outside" / "Episode.mkv")
            )

            self.assertNotIn("library-1", self.runtime._reconcile_targets)
            self.assertNotIn("library-1", self.runtime._reconcile_due)

    def _create_durable_targets(self):
        self.db.execute(
            "CREATE TABLE library_reconcile_targets (library_id TEXT NOT NULL, "
            "top_level_root TEXT NOT NULL, debounce_until REAL NOT NULL, "
            "event_count INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1, "
            "first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, "
            "move_group TEXT, move_started_at FLOAT, PRIMARY KEY (library_id,top_level_root))"
        )

    def test_durable_reconcile_with_no_due_targets_is_a_noop(self):
        self._create_durable_targets()
        self.db.execute(
            "INSERT INTO library_reconcile_targets(library_id,top_level_root,debounce_until,event_count,revision,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?)",
            ("library-1", "Show", time.time() + 60, 1, 1, "before", "before"),
        )
        job = self.runtime.enqueue("library-1", "reconcile")
        self.runtime._cancel_events[job["id"]] = threading.Event()
        with patch("app.library.LibraryScanner.scan") as scan:
            self.runtime._execute_job(job["id"], "library-1", "reconcile")
        scan.assert_not_called()
        self.assertEqual(
            self.db.execute(
                "SELECT state,message FROM library_jobs WHERE id=?", (job["id"],)
            )[0],
            ("completed", "No due watcher targets"),
        )
        self.assertEqual(
            self.db.execute("SELECT top_level_root FROM library_reconcile_targets"),
            [("Show",)],
        )

    def test_restart_reloads_durable_watcher_targets(self):
        self._create_durable_targets()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute(
                "UPDATE libraries SET directory=? WHERE id='library-1'", (str(root),)
            )
            self.runtime.request_reconcile(
                "library-1", str(root / "Show" / "Episode.mkv")
            )
            self.db.execute(
                "UPDATE library_reconcile_targets SET debounce_until=?",
                (time.time() - 1,),
            )
            self.runtime._reconcile_target_cache.clear()
            self.runtime._reconcile_cache_loaded.clear()
            self.runtime._reconcile_pending.clear()
            self.runtime._reconcile_table_available = None
            job = self.runtime.enqueue("library-1", "reconcile")
            self.runtime._recover_active_jobs()
            self.runtime._cancel_events[job["id"]] = threading.Event()

            with patch("app.library.LibraryScanner.scan") as scan:
                self.runtime._execute_job(job["id"], "library-1", "reconcile")

            self.assertEqual(scan.call_args.kwargs["targets"], {"Show"})
            self.assertEqual(
                self.db.execute("SELECT COUNT(*) FROM library_reconcile_targets")[0][0],
                0,
            )

    def test_durable_reconcile_keeps_newer_revision_after_scan(self):
        self._create_durable_targets()
        self.db.execute(
            "INSERT INTO library_reconcile_targets(library_id,top_level_root,debounce_until,event_count,revision,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?)",
            ("library-1", "Show", time.time() - 1, 1, 1, "before", "before"),
        )
        job = self.runtime.enqueue("library-1", "reconcile")
        self.runtime._cancel_events[job["id"]] = threading.Event()

        def scan_and_receive_event(*_args, **_kwargs):
            self.db.execute(
                "UPDATE library_reconcile_targets SET revision=2,debounce_until=? WHERE library_id=? AND top_level_root=?",
                (time.time() + 60, "library-1", "Show"),
            )

        with patch(
            "app.library.LibraryScanner.scan", side_effect=scan_and_receive_event
        ) as scan:
            self.runtime._execute_job(job["id"], "library-1", "reconcile")
        scan.assert_called_once()
        self.assertEqual(
            self.db.execute(
                "SELECT revision FROM library_reconcile_targets WHERE library_id='library-1' AND top_level_root='Show'"
            )[0][0],
            2,
        )

    def test_durable_targets_collapse_case_variants_and_keep_latest_spelling(self):
        self._create_durable_targets()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute(
                "UPDATE libraries SET directory=? WHERE id='library-1'", (str(root),)
            )
            with patch(
                "app.library.os.path.normcase",
                side_effect=lambda value: str(value).lower(),
            ):
                self.runtime.request_reconcile(
                    "library-1", str(root / "Show" / "one.mkv")
                )
                self.runtime.request_reconcile(
                    "library-1", str(root / "show" / "two.mkv")
                )
            self.runtime._flush_reconcile_updates(force=True)
            self.assertEqual(
                self.db.execute(
                    "SELECT top_level_root,event_count,revision FROM library_reconcile_targets"
                ),
                [("show", 2, 2)],
            )

    def test_durable_reconcile_batches_follow_up_events_until_flush(self):
        self._create_durable_targets()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute(
                "UPDATE libraries SET directory=? WHERE id='library-1'", (str(root),)
            )
            self.runtime.request_reconcile(
                "library-1", str(root / "Show" / "Episode.mkv")
            )
            for index in range(100):
                self.runtime.request_reconcile(
                    "library-1", str(root / "Show" / f"Episode-{index}.mkv")
                )

            self.assertEqual(
                self.db.execute(
                    "SELECT event_count,revision FROM library_reconcile_targets"
                ),
                [(1, 1)],
            )

            self.runtime._flush_reconcile_updates(force=True)

            self.assertEqual(
                self.db.execute(
                    "SELECT event_count,revision FROM library_reconcile_targets"
                ),
                [(101, 101)],
            )

    def _scan_due_targets(self):
        job = self.runtime.enqueue("library-1", "reconcile")
        self.runtime._cancel_events[job["id"]] = threading.Event()
        with patch("app.library.LibraryScanner.scan") as scan:
            self.runtime._execute_job(job["id"], "library-1", "reconcile")
        return scan.call_args.kwargs["targets"] if scan.call_args else set()

    def test_watcher_move_stays_together_after_either_root_changes_and_restart(self):
        self._create_durable_targets()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute("UPDATE libraries SET directory=?", (str(root),))
            handler = _LibraryChangeHandler(self.runtime, "library-1")
            for index, touched in enumerate(("From", "To")):
                with self.subTest(touched=touched):
                    base = 100 + index * 60
                    with patch("app.library.time.time", return_value=base):
                        handler.on_any_event(
                            DirMovedEvent(str(root / "From"), str(root / "To"))
                        )
                        handler.on_any_event(
                            FileModifiedEvent(str(root / "Independent" / "Movie.mp4"))
                        )
                    with patch("app.library.time.time", return_value=base + 4):
                        handler.on_any_event(
                            FileModifiedEvent(str(root / touched / "Movie.mp4"))
                        )
                        self.runtime._flush_reconcile_updates(force=True)
                    self.runtime._reconcile_target_cache.clear()
                    self.runtime._reconcile_cache_loaded.clear()
                    self.runtime._reconcile_pending.clear()
                    with patch("app.library.time.time", return_value=base + 6):
                        self.assertEqual(self._scan_due_targets(), {"Independent"})
                    self.assertEqual(
                        self.db.execute(
                            "SELECT top_level_root,debounce_until FROM library_reconcile_targets "
                            "ORDER BY top_level_root"
                        ),
                        [("From", base + 9), ("To", base + 9)],
                    )
                    with patch("app.library.time.time", return_value=base + 10):
                        self.assertEqual(self._scan_due_targets(), {"From", "To"})
                    self.assertEqual(
                        self.db.execute(
                            "SELECT top_level_root FROM library_reconcile_targets"
                        ),
                        [],
                    )

    def test_watcher_chained_move_preserves_entire_cohort_through_new_revision(self):
        self._create_durable_targets()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute("UPDATE libraries SET directory=?", (str(root),))
            handler = _LibraryChangeHandler(self.runtime, "library-1")
            with patch("app.library.time.time", return_value=100):
                handler.on_any_event(
                    DirMovedEvent(str(root / "Old"), str(root / "Middle"))
                )
            with patch("app.library.time.time", return_value=104):
                handler.on_any_event(
                    DirMovedEvent(str(root / "Middle"), str(root / "New"))
                )
            job = self.runtime.enqueue("library-1", "reconcile")
            self.runtime._cancel_events[job["id"]] = threading.Event()

            def event_during_scan(*_args, **_kwargs):
                handler.on_any_event(FileModifiedEvent(str(root / "New" / "Movie.mp4")))

            with (
                patch("app.library.time.time", return_value=110),
                patch(
                    "app.library.LibraryScanner.scan", side_effect=event_during_scan
                ) as scan,
            ):
                self.runtime._execute_job(job["id"], "library-1", "reconcile")
                self.assertEqual(
                    scan.call_args.kwargs["targets"], {"Old", "Middle", "New"}
                )
                self.assertEqual(self._scan_due_targets(), set())
            with patch("app.library.time.time", return_value=116):
                self.assertEqual(self._scan_due_targets(), {"Old", "Middle", "New"})
            self.assertEqual(
                self.db.execute("SELECT top_level_root FROM library_reconcile_targets"),
                [],
            )

    def test_watcher_move_links_already_queued_roots_durably(self):
        self._create_durable_targets()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute("UPDATE libraries SET directory=?", (str(root),))
            handler = _LibraryChangeHandler(self.runtime, "library-1")
            with patch("app.library.time.time", return_value=100):
                handler.on_any_event(
                    FileModifiedEvent(str(root / "From" / "Movie.mp4"))
                )
                handler.on_any_event(FileModifiedEvent(str(root / "To" / "Movie.mp4")))
            with patch("app.library.time.time", return_value=104):
                handler.on_any_event(
                    DirMovedEvent(str(root / "From"), str(root / "To"))
                )
            self.runtime._reconcile_target_cache.clear()
            self.runtime._reconcile_cache_loaded.clear()
            self.runtime._reconcile_pending.clear()
            with patch("app.library.time.time", return_value=108):
                handler.on_any_event(FileModifiedEvent(str(root / "To" / "Movie.mp4")))
            with patch("app.library.time.time", return_value=110):
                self.assertEqual(self._scan_due_targets(), set())
            with patch("app.library.time.time", return_value=114):
                self.assertEqual(self._scan_due_targets(), {"From", "To"})

    def test_watcher_move_debounce_has_a_bound_during_repeated_events(self):
        self._create_durable_targets()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.db.execute("UPDATE libraries SET directory=?", (str(root),))
            handler = _LibraryChangeHandler(self.runtime, "library-1")
            with patch("app.library.time.time", return_value=100):
                handler.on_any_event(
                    DirMovedEvent(str(root / "From"), str(root / "To"))
                )
            for replay in (104, 108, 112, 116, 120, 124, 128, 132):
                with patch("app.library.time.time", return_value=replay):
                    handler.on_any_event(
                        FileModifiedEvent(str(root / "To" / "Movie.mp4"))
                    )
            with patch("app.library.time.time", return_value=132):
                self.assertEqual(self._scan_due_targets(), {"From", "To"})

    def test_root_locks_follow_platform_case_semantics(self):
        upper = self.runtime._root_lock("Show", "Show")
        lower = self.runtime._root_lock("Show", "show")
        if os.path.normcase("Show") == os.path.normcase("show"):
            self.assertIs(upper, lower)
        else:
            self.assertIsNot(upper, lower)


if __name__ == "__main__":
    unittest.main()
