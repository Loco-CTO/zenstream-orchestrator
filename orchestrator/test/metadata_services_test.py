import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from app.database import DatabaseHandler
from app.metadata_services import (
    MetadataAssetExecutor,
    MetadataImageIngestService,
    MetadataIngestService,
    MetadataReadService,
    MetadataSearchProjection,
    _asset_version,
    merge_music_projection_fallback,
    metadata_fetch_activity,
)
from app.models.metadata import IMAGE_LANGUAGE_SCHEMA, MetadataCache


class _Settings:
    def __init__(self, locales):
        self._locales = locales

    def get(self):
        return list(self._locales)

    @staticmethod
    def prefer_no_language_for_backdrop():
        return False


def _create_projection_tables(database):
    for statement in (
        "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT)",
        "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,provider_id TEXT,is_primary INTEGER)",
        "CREATE TABLE catalog_search(entity_id TEXT,library_id TEXT,locale TEXT,title TEXT)",
        "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER,PRIMARY KEY(entity_id,locale))",
        "CREATE TABLE catalog_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,PRIMARY KEY(gram,entity_id,locale))",
        "CREATE TABLE catalog_root_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,title_sort TEXT,runtime_sort REAL,PRIMARY KEY(gram,entity_id,locale))",
        "CREATE TABLE catalog_item_genres(entity_id TEXT,locale TEXT,genre_key TEXT,genre_name TEXT,PRIMARY KEY(entity_id,locale,genre_key))",
        "CREATE TABLE catalog_artwork_selection(entity_id TEXT,locale TEXT,image_type TEXT,provider TEXT,local_path TEXT,blur_hash TEXT,version TEXT,updated_at TEXT,PRIMARY KEY(entity_id,locale,image_type))",
        "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,local_path TEXT,fetched_at TEXT,blur_hash TEXT)",
        "CREATE TABLE media_files(entity_id TEXT,relative_path TEXT,role TEXT,quick_fingerprint TEXT,image_blur_hash TEXT)",
    ):
        database.execute(statement)


def _encoded_metadata(payload):
    return json.dumps({"_imageLanguageSchema": IMAGE_LANGUAGE_SCHEMA, **payload})


class _Fetcher:
    def __init__(self):
        self.calls = []
        self.cache = object()

    def fetch(self, provider, entity_type, provider_id, locale, force=False):
        self.calls.append((provider, entity_type, provider_id, locale, force))
        return {
            "title": locale,
            "images": [
                {
                    "type": "Primary",
                    "url": f"https://images.example/{locale}.jpg",
                    "language": locale,
                }
            ],
        }


class _BulkFetcher(_Fetcher):
    def __init__(self):
        super().__init__()
        self.bulk_calls = []

    def fetch_locales(self, provider, entity_type, provider_id, locales, force=False):
        self.bulk_calls.append(
            (provider, entity_type, provider_id, tuple(locales), force)
        )
        return {locale: {"title": locale, "images": []} for locale in locales}


class _ProjectAwareFetcher(_BulkFetcher):
    def __init__(self):
        super().__init__()
        self.project_flags = []
        self.cache = SimpleNamespace(db=object())

    def fetch_locales(
        self,
        provider,
        entity_type,
        provider_id,
        locales,
        force=False,
        *,
        project=True,
        target_entity_id=None,
    ):
        self.project_flags.append(project)
        return super().fetch_locales(
            provider, entity_type, provider_id, locales, force=force
        )


class _ImageCache:
    def __init__(self, db):
        self.db = db
        self.rows = []

    def put_image(self, *values):
        self.rows.append(values)


class MetadataServicesTest(unittest.TestCase):
    def test_trailer_resolution_uses_regional_match_then_configured_english(self):
        payloads = {
            ("tmdb", "ja-JP"): {
                "trailers": [
                    {"url": "https://youtube.com/ja-jp", "language": "ja-JP"},
                    {"url": "https://youtube.com/ja-us", "language": "ja-US"},
                ]
            },
            ("tmdb", "en-US"): {
                "trailers": [{"url": "https://youtube.com/en", "language": "en-US"}]
            },
            ("tmdb", "fr-FR"): {
                "trailers": [{"url": "https://youtube.com/fr", "language": "fr-FR"}]
            },
        }
        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["ja-JP", "en-US"]),
        ):
            selected = MetadataReadService._localized_trailers(
                payloads, ["tmdb"], "ja-JP", "fr-FR"
            )
        self.assertEqual(
            [value["url"] for value in selected],
            ["https://youtube.com/ja-jp"],
        )

    def test_trailer_resolution_allows_neutral_media_metadata(self):
        payloads = {
            ("tmdb", "ja"): {"trailers": [{"url": "https://youtube.com/neutral"}]},
            ("tmdb", "fr-FR"): {
                "trailers": [{"url": "https://youtube.com/fr", "language": "fr-FR"}]
            },
        }
        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["ja-JP"]),
        ):
            selected = MetadataReadService._localized_trailers(
                payloads, ["tmdb"], "ja-JP", "ja-JP"
            )
        self.assertEqual(
            [value["url"] for value in selected], ["https://youtube.com/neutral"]
        )

    def test_asset_version_changes_when_same_url_bytes_change(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "image.webp"
            target.write_bytes(b"first")
            first = _asset_version(target, "https://images.example/poster")
            target.write_bytes(b"second")
            second = _asset_version(target, "https://images.example/poster")
            self.assertNotEqual(first, second)

    def test_secondary_provider_does_not_replace_primary_artwork_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler("sqlite", {}, str(Path(directory) / "db.sqlite"))
            primary_path = Path(directory) / "primary.webp"
            secondary_path = Path(directory) / "secondary.webp"
            refreshed_logo_path = Path(directory) / "secondary-logo-refreshed.webp"
            primary_path.write_bytes(b"primary")
            secondary_path.write_bytes(b"secondary")
            refreshed_logo_path.write_bytes(b"secondary-logo-refreshed")
            try:
                for statement in (
                    "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT)",
                    "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,provider_id TEXT,is_primary INTEGER)",
                    "CREATE TABLE catalog_search(entity_id TEXT,library_id TEXT,locale TEXT,title TEXT)",
                    "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER,PRIMARY KEY(entity_id,locale))",
                    "CREATE TABLE catalog_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,PRIMARY KEY(gram,entity_id,locale))",
                    "CREATE TABLE catalog_root_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,title_sort TEXT,PRIMARY KEY(gram,entity_id,locale))",
                    "CREATE TABLE catalog_item_genres(entity_id TEXT,locale TEXT,genre_key TEXT,genre_name TEXT,PRIMARY KEY(entity_id,locale,genre_key))",
                    "CREATE TABLE catalog_artwork_selection(entity_id TEXT,locale TEXT,image_type TEXT,provider TEXT,local_path TEXT,blur_hash TEXT,version TEXT,updated_at TEXT,PRIMARY KEY(entity_id,locale,image_type))",
                    "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,local_path TEXT,fetched_at TEXT,blur_hash TEXT)",
                    "CREATE TABLE media_files(entity_id TEXT,relative_path TEXT,role TEXT,quick_fingerprint TEXT,image_blur_hash TEXT)",
                ):
                    database.execute(statement)
                database.execute(
                    "INSERT INTO library_entities VALUES('movie','library',NULL,'movie')"
                )
                database.execute(
                    "INSERT INTO entity_provider_ids VALUES('movie','tmdb','1',1)"
                )
                database.execute(
                    "INSERT INTO entity_provider_ids VALUES('movie','tvdb','2',0)"
                )
                database.execute(
                    "INSERT INTO media_files VALUES('movie','poster.jpg','image','local-v1','local-blur')"
                )
                database.execute(
                    "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        "tmdb",
                        "movie",
                        "1",
                        "en",
                        "Primary",
                        "https://primary",
                        str(primary_path),
                        "1",
                        "hash-primary",
                    ),
                )
                database.execute(
                    "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        "tvdb",
                        "movie",
                        "2",
                        "en",
                        "Primary",
                        "https://secondary",
                        str(secondary_path),
                        "2",
                        "hash-secondary",
                    ),
                )
                database.execute(
                    "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        "tvdb",
                        "movie",
                        "2",
                        "en",
                        "Logo",
                        "https://secondary-logo",
                        str(secondary_path),
                        "2",
                        None,
                    ),
                )
                MetadataSearchProjection(database).project(
                    "tmdb",
                    "movie",
                    "1",
                    "en",
                    {
                        "title": "Movie",
                        "images": [
                            {
                                "type": "Primary",
                                "url": "https://primary",
                                "language": "en",
                            }
                        ],
                    },
                )
                MetadataSearchProjection(database).project(
                    "tvdb",
                    "movie",
                    "2",
                    "en",
                    {
                        "title": "Secondary",
                        "images": [
                            {
                                "type": "Primary",
                                "url": "https://secondary",
                                "language": "en",
                            },
                            {
                                "type": "Logo",
                                "url": "https://secondary-logo",
                                "language": "en",
                            },
                        ],
                    },
                )
                self.assertEqual(
                    database.read_execute(
                        "SELECT local_path,blur_hash FROM catalog_artwork_selection WHERE entity_id='movie' AND locale='en' AND image_type='Primary'"
                    ),
                    [(str(primary_path), "hash-primary")],
                )
                database.execute(
                    "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        "tvdb",
                        "movie",
                        "2",
                        "en",
                        "Logo",
                        "https://secondary-logo",
                        str(refreshed_logo_path),
                        "3",
                        None,
                    ),
                )
                MetadataSearchProjection(database).project(
                    "tvdb",
                    "movie",
                    "2",
                    "en",
                    {
                        "images": [
                            {
                                "type": "Logo",
                                "url": "https://secondary-logo",
                                "language": "en",
                            }
                        ]
                    },
                )
                self.assertEqual(
                    database.read_execute(
                        "SELECT local_path FROM catalog_artwork_selection WHERE entity_id='movie' AND locale='en' AND image_type='Logo'"
                    ),
                    [(str(refreshed_logo_path),)],
                )
                self.assertEqual(
                    database.read_execute(
                        "SELECT local_path FROM catalog_artwork_selection WHERE entity_id='movie' AND locale='en' AND image_type='Primary'"
                    ),
                    [(str(primary_path),)],
                )
                projected = json.loads(
                    database.read_execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id='movie' AND locale='en'"
                    )[0][0]
                )
                self.assertTrue(
                    projected["images"]["Primary"]["url"].endswith("v=local-v1")
                )
                database.execute(
                    "UPDATE media_files SET quick_fingerprint='local-v2' WHERE entity_id='movie'"
                )
                MetadataSearchProjection(database).project(
                    "tmdb",
                    "movie",
                    "1",
                    "en",
                    {
                        "title": "Movie",
                        "images": [
                            {
                                "type": "Primary",
                                "url": "https://primary",
                                "language": "en",
                            }
                        ],
                    },
                )
                refreshed = json.loads(
                    database.read_execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id='movie' AND locale='en'"
                    )[0][0]
                )
                self.assertTrue(
                    refreshed["images"]["Primary"]["url"].endswith("v=local-v2")
                )
                database.execute("DELETE FROM media_files WHERE entity_id='movie'")
                MetadataSearchProjection(database).project(
                    "tmdb",
                    "movie",
                    "1",
                    "en",
                    {
                        "title": "Movie",
                        "images": [
                            {
                                "type": "Primary",
                                "url": "https://primary",
                                "language": "en",
                            }
                        ],
                    },
                )
                without_local = json.loads(
                    database.read_execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id='movie' AND locale='en'"
                    )[0][0]
                )
                self.assertNotIn(
                    "v=local-v2", without_local["images"]["Primary"]["url"]
                )
                self.assertEqual(
                    without_local["_catalogArtworkProviders"]["Primary"], "tmdb"
                )
            finally:
                database.close()

    def test_local_metadata_fields_override_provider_and_restore_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler("sqlite", {}, str(Path(directory) / "db.sqlite"))
            try:
                for statement in (
                    "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT)",
                    "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,provider_id TEXT,is_primary INTEGER)",
                    "CREATE TABLE catalog_search(entity_id TEXT,library_id TEXT,locale TEXT,title TEXT)",
                    "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER,PRIMARY KEY(entity_id,locale))",
                    "CREATE TABLE catalog_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,PRIMARY KEY(gram,entity_id,locale))",
                    "CREATE TABLE catalog_root_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,title_sort TEXT,PRIMARY KEY(gram,entity_id,locale))",
                    "CREATE TABLE catalog_item_genres(entity_id TEXT,locale TEXT,genre_key TEXT,genre_name TEXT,PRIMARY KEY(entity_id,locale,genre_key))",
                    "CREATE TABLE catalog_artwork_selection(entity_id TEXT,locale TEXT,image_type TEXT,provider TEXT,local_path TEXT,blur_hash TEXT,version TEXT,updated_at TEXT,PRIMARY KEY(entity_id,locale,image_type))",
                    "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,local_path TEXT,fetched_at TEXT,blur_hash TEXT)",
                ):
                    database.execute(statement)
                database.execute(
                    "INSERT INTO library_entities VALUES('movie','library',NULL,'movie')"
                )
                database.execute(
                    "INSERT INTO entity_provider_ids VALUES('movie','tmdb','1',1)"
                )
                database.execute(
                    "INSERT INTO entity_provider_ids VALUES('movie','local','movie',0)"
                )

                projection = MetadataSearchProjection(database)
                projection.project(
                    "tmdb",
                    "movie",
                    "1",
                    "en",
                    {"title": "Provider title", "overview": "Provider overview"},
                )
                projection.project(
                    "local",
                    "movie",
                    "movie",
                    "en",
                    {"title": "NFO title", "overview": "NFO overview"},
                    replace_metadata=True,
                )
                projection.project(
                    "tmdb",
                    "movie",
                    "1",
                    "en",
                    {
                        "title": "Refreshed provider title",
                        "overview": "Refreshed provider overview",
                    },
                )
                projected = json.loads(
                    database.read_execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id='movie' AND locale='en'"
                    )[0][0]
                )
                self.assertEqual(projected["title"], "NFO title")
                self.assertEqual(projected["overview"], "NFO overview")

                projection.project(
                    "local",
                    "movie",
                    "movie",
                    "en",
                    {},
                    replace_metadata=True,
                )
                restored = json.loads(
                    database.read_execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id='movie' AND locale='en'"
                    )[0][0]
                )
                self.assertEqual(restored["title"], "Refreshed provider title")
                self.assertEqual(restored["overview"], "Refreshed provider overview")
            finally:
                database.close()

    def test_factual_projection_uses_secondary_fallback_and_rebuilds_values(self):
        _create_projection_tables(self.db)
        self.db.execute(
            "INSERT INTO library_entities VALUES('episode','library',NULL,'episode')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('episode','tvdb','tvdb-1',1)"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('episode','tmdb','tmdb-1',0)"
        )
        secondary = {
            "title": "Secondary",
            "communityRating": 8.2,
            "criticRating": 7.4,
            "date": "2020-01-01",
            "runtimeMinutes": 22,
            "ids": [{"provider": "tmdb", "id": "tmdb-1"}],
            "children": ["tmdb-child"],
            "images": [],
        }
        primary = {
            "title": "Primary",
            "runtimeMinutes": 24,
            "ids": [{"provider": "tvdb", "id": "tvdb-1"}],
            "children": ["tvdb-child"],
            "images": [],
        }
        self.db.execute(
            "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
            (
                "tmdb",
                "episode",
                "tmdb-1",
                "en",
                _encoded_metadata(secondary),
                "now",
                "later",
            ),
        )
        self.db.execute(
            "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
            (
                "tvdb",
                "episode",
                "tvdb-1",
                "en",
                _encoded_metadata(primary),
                "now",
                "later",
            ),
        )
        projection = MetadataSearchProjection(self.db)
        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["en"]),
        ):
            projection.project("tmdb", "episode", "tmdb-1", "en", secondary)
            projection.project(
                "tvdb",
                "episode",
                "tvdb-1",
                "en",
                primary,
                replace_metadata=True,
            )
        projected = json.loads(
            self.db.execute(
                "SELECT payload FROM catalog_item_projection WHERE entity_id='episode'"
            )[0][0]
        )
        self.assertEqual(projected["title"], "Primary")
        self.assertEqual(projected["communityRating"], 8.2)
        self.assertEqual(projected["criticRating"], 7.4)
        self.assertEqual(projected["date"], "2020-01-01")
        self.assertEqual(projected["runtimeMinutes"], 24)
        self.assertEqual(projected["ids"], primary["ids"])
        self.assertEqual(projected["children"], primary["children"])

        primary_with_facts = {
            **primary,
            "communityRating": 7.1,
            "date": "2026-02-03",
        }
        self.db.execute(
            "UPDATE metadata_cache SET payload=? WHERE provider='tvdb'",
            (_encoded_metadata(primary_with_facts),),
        )
        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["en"]),
        ):
            projection.project(
                "tvdb",
                "episode",
                "tvdb-1",
                "en",
                primary_with_facts,
                replace_metadata=True,
            )
        projected = json.loads(
            self.db.execute(
                "SELECT payload FROM catalog_item_projection WHERE entity_id='episode'"
            )[0][0]
        )
        self.assertEqual(projected["communityRating"], 7.1)
        self.assertEqual(projected["date"], "2026-02-03")

        secondary_without_facts = {"title": "Secondary", "images": []}
        primary_without_facts = {"title": "Primary", "images": []}
        self.db.execute(
            "UPDATE metadata_cache SET payload=? WHERE provider='tmdb'",
            (_encoded_metadata(secondary_without_facts),),
        )
        self.db.execute(
            "UPDATE metadata_cache SET payload=? WHERE provider='tvdb'",
            (_encoded_metadata(primary_without_facts),),
        )
        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["en"]),
        ):
            projection.project(
                "tvdb",
                "episode",
                "tvdb-1",
                "en",
                primary_without_facts,
                replace_metadata=True,
            )
        projected = json.loads(
            self.db.execute(
                "SELECT payload FROM catalog_item_projection WHERE entity_id='episode'"
            )[0][0]
        )
        self.assertNotIn("communityRating", projected)
        self.assertNotIn("criticRating", projected)
        self.assertNotIn("date", projected)

    def test_local_factual_override_survives_primary_refresh_and_restores_fallback(
        self,
    ):
        _create_projection_tables(self.db)
        self.db.execute(
            "INSERT INTO library_entities VALUES('episode','library',NULL,'episode')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('episode','tvdb','tvdb-1',1)"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('episode','tmdb','tmdb-1',0)"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('episode','local','episode',0)"
        )
        secondary = {"title": "Secondary", "communityRating": 8.2, "images": []}
        primary = {"title": "Primary", "images": []}
        local = {"title": "Local", "communityRating": 9.5, "images": []}
        for provider, provider_id, payload in (
            ("tmdb", "tmdb-1", secondary),
            ("tvdb", "tvdb-1", primary),
            ("local", "episode", local),
        ):
            self.db.execute(
                "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
                (
                    provider,
                    "episode",
                    provider_id,
                    "en",
                    _encoded_metadata(payload),
                    "now",
                    "later",
                ),
            )
        projection = MetadataSearchProjection(self.db)
        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["en"]),
        ):
            projection.project("tmdb", "episode", "tmdb-1", "en", secondary)
            projection.project(
                "tvdb",
                "episode",
                "tvdb-1",
                "en",
                primary,
                replace_metadata=True,
            )
            projection.project(
                "local",
                "episode",
                "episode",
                "en",
                local,
                replace_metadata=True,
            )
            projection.project(
                "tvdb",
                "episode",
                "tvdb-1",
                "en",
                primary,
                replace_metadata=True,
            )
        projected = json.loads(
            self.db.execute(
                "SELECT payload FROM catalog_item_projection WHERE entity_id='episode'"
            )[0][0]
        )
        self.assertEqual(projected["communityRating"], 9.5)

        self.db.execute(
            "UPDATE metadata_cache SET payload=? WHERE provider='local'",
            (_encoded_metadata({"title": "Local", "images": []}),),
        )
        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["en"]),
        ):
            projection.project(
                "local",
                "episode",
                "episode",
                "en",
                {"title": "Local", "images": []},
                replace_metadata=True,
            )
        projected = json.loads(
            self.db.execute(
                "SELECT payload FROM catalog_item_projection WHERE entity_id='episode'"
            )[0][0]
        )
        self.assertEqual(projected["communityRating"], 8.2)

    def setUp(self):
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        self.db.execute(
            "CREATE TABLE metadata_cache(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,payload TEXT,fetched_at TEXT,expires_at TEXT)"
        )

    def tearDown(self):
        self.db.close()

    def test_asset_executor_deduplicates_pending_work(self):
        executor = MetadataAssetExecutor(max_workers=1)
        calls = []
        started = threading.Event()
        release = threading.Event()

        def first_work():
            calls.append(1)
            started.set()
            release.wait(5)

        try:
            executor.submit(("tmdb", "movie", "10", "en", "digest"), first_work)
            self.assertTrue(started.wait(5))
            executor.submit(
                ("tmdb", "movie", "10", "en", "digest"), lambda: calls.append(2)
            )
            release.set()
            executor.drain(5)
        finally:
            executor.shutdown()
        self.assertEqual(calls, [1])
        diagnostics = executor.diagnostics()
        self.assertEqual(diagnostics["submitted"], 1)
        self.assertEqual(diagnostics["coalesced"], 1)
        self.assertEqual(diagnostics["pending"], 0)

    def test_asset_executor_try_submit_does_not_wait_when_capacity_is_full(self):
        executor = MetadataAssetExecutor(max_workers=1)
        started = threading.Event()
        release = threading.Event()

        def first_work():
            started.set()
            release.wait(5)

        try:
            executor.submit(("artwork-variant", "first"), first_work)
            self.assertTrue(started.wait(5))
            with patch.object(
                executor._pending_capacity, "acquire", return_value=False
            ):
                self.assertIsNone(
                    executor.try_submit_future(
                        ("artwork-variant", "second"), lambda: None
                    )
                )
            release.set()
            executor.drain(5)
        finally:
            release.set()
            executor.shutdown()

    def test_asset_executor_submit_once_deduplicates_completed_work(self):
        executor = MetadataAssetExecutor(max_workers=1)
        calls = []
        key = ("music-cache-repair", "artist-1")
        try:
            executor.submit_once(key, lambda: calls.append(1))
            executor.drain(5)
            executor.submit_once(key, lambda: calls.append(2))
            executor.drain(5)
        finally:
            executor.shutdown()
        self.assertEqual(calls, [1])

    def test_music_cached_artwork_does_not_requeue_current_assets(self):
        fetcher = _Fetcher()
        image_ingest = MagicMock()
        image_ingest.documents_are_current.return_value = True
        asset_queue = MagicMock()
        document = {
            "title": "Album",
            "images": [
                {
                    "type": "Primary",
                    "url": "https://images.example/album.jpg",
                }
            ],
        }

        with patch("app.metadata_services.asset_executor", asset_queue):
            ingest = MetadataIngestService(
                fetcher,
                _Settings(["en"]),
                image_ingest=image_ingest,
                background_assets=True,
            )
            ingest.ingest_document(
                "musicbrainz",
                "release",
                "release-1",
                "en",
                document,
                target_entity_id="release-entity",
            )

        asset_queue.submit.assert_not_called()
        image_ingest.documents_are_current.assert_called_once()

    def test_music_changed_artwork_document_still_queues_assets(self):
        fetcher = _Fetcher()
        image_ingest = MagicMock()
        image_ingest.documents_are_current.side_effect = [True, False]
        asset_queue = MagicMock()
        first = {"title": "Album", "images": []}
        changed = {
            "title": "Album",
            "images": [
                {
                    "type": "Primary",
                    "url": "https://images.example/new-album.jpg",
                }
            ],
        }

        with patch("app.metadata_services.asset_executor", asset_queue):
            ingest = MetadataIngestService(
                fetcher,
                _Settings(["en"]),
                image_ingest=image_ingest,
                background_assets=True,
            )
            ingest.ingest_document(
                "musicbrainz",
                "release",
                "release-1",
                "en",
                first,
                target_entity_id="release-entity",
            )
            ingest.ingest_document(
                "musicbrainz",
                "release",
                "release-1",
                "en",
                changed,
                target_entity_id="release-entity",
            )

        asset_queue.submit.assert_called_once()

    def test_music_scan_asset_mode_queues_assets_while_video_mode_waits(self):
        fetcher = _Fetcher()
        image_ingest = MagicMock()
        credit_ingest = MagicMock()
        asset_queue = MagicMock()
        document = {"title": "Album", "images": []}

        with patch("app.metadata_services.asset_executor", asset_queue):
            music_ingest = MetadataIngestService(
                fetcher,
                _Settings(["en"]),
                image_ingest=image_ingest,
                credit_ingest=credit_ingest,
                background_assets=True,
            )
            music_ingest.ingest_document(
                "musicbrainz",
                "release",
                "release-1",
                "en",
                document,
                target_entity_id="release-entity",
            )

            asset_queue.submit.assert_called_once()
            asset_queue.submit_wait.assert_not_called()

            asset_queue.reset_mock()
            video_ingest = MetadataIngestService(
                fetcher,
                _Settings(["en"]),
                image_ingest=image_ingest,
                credit_ingest=credit_ingest,
                background_assets=False,
            )
            video_ingest.ingest_document(
                "tmdb",
                "movie",
                "movie-1",
                "en",
                document,
                target_entity_id="movie-entity",
            )

            asset_queue.submit.assert_not_called()
            asset_queue.submit_wait.assert_called_once()

    def test_asset_work_key_keeps_target_entities_separate(self):
        fetcher = _Fetcher()
        image_ingest = MagicMock()
        asset_queue = MagicMock()
        document = {"title": "Album", "images": []}

        with patch("app.metadata_services.asset_executor", asset_queue):
            service = MetadataIngestService(
                fetcher,
                _Settings(["en"]),
                image_ingest=image_ingest,
                background_assets=True,
            )
            service.ingest_document(
                "musicbrainz",
                "release",
                "release-1",
                "en",
                document,
                target_entity_id="release-entity-a",
            )
            service.ingest_document(
                "musicbrainz",
                "release",
                "release-1",
                "en",
                document,
                target_entity_id="release-entity-b",
            )

        self.assertEqual(asset_queue.submit.call_count, 2)
        first_key = asset_queue.submit.call_args_list[0].args[0]
        second_key = asset_queue.submit.call_args_list[1].args[0]
        self.assertNotEqual(first_key, second_key)
        self.assertEqual(first_key[3], "release-entity-a")
        self.assertEqual(second_key[3], "release-entity-b")

    def test_ingest_document_can_defer_asset_reprojection(self):
        fetcher = _Fetcher()
        image_ingest = MagicMock()
        service = MetadataIngestService(
            fetcher,
            _Settings(["en"]),
            image_ingest=image_ingest,
            background_assets=False,
        )

        with patch.object(service, "_reproject_music_assets") as reproject:
            service.ingest_document(
                "tmdb",
                "movie",
                "movie-1",
                "en",
                {"title": "Movie", "images": []},
                reproject_assets=False,
            )

        image_ingest.ingest.assert_called_once_with(
            "tmdb",
            "movie",
            "movie-1",
            "en",
            {"title": "Movie", "images": []},
            force=False,
            complete_batch=True,
            project=False,
        )
        reproject.assert_not_called()

    def test_music_read_fallback_uses_requested_neutral_and_english_tiers(self):
        def cache(provider, provider_id, locale, payload):
            self.db.execute(
                "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
                (
                    provider,
                    "artist",
                    provider_id,
                    locale,
                    json.dumps({"_imageLanguageSchema": 3, **payload}),
                    "now",
                    "later",
                ),
            )

        cache(
            "musicbrainz",
            "mb-artist",
            "",
            {"title": "Neutral title", "images": []},
        )
        cache(
            "lastfm",
            "lastfm-artist",
            "ja",
            {"title": "Japanese title", "overview": "Read more on Last.fm"},
        )
        cache(
            "lastfm",
            "lastfm-artist",
            "en",
            {"overview": "English biography"},
        )

        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["en", "ja"]),
        ):
            value = MetadataReadService(self.db).resolve_raw(
                "artist",
                [
                    {"provider": "musicbrainz", "id": "mb-artist"},
                    {"provider": "lastfm", "id": "lastfm-artist"},
                ],
                "ja",
            )

        self.assertEqual(value["title"], "Japanese title")
        self.assertEqual(value["overview"], "English biography")

    def test_music_credits_prefer_neutral_musicbrainz_over_localized_lastfm(self):
        credits = [
            {"id": "mb-aiobahn", "name": "Aiobahn", "joinPhrase": " feat. "},
            {"id": "mb-uisekai", "name": "ヰ世界情緒", "joinPhrase": ""},
        ]

        def cache(provider, entity_type, provider_id, locale, payload):
            self.db.execute(
                "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
                (
                    provider,
                    entity_type,
                    provider_id,
                    locale,
                    json.dumps({"_imageLanguageSchema": 3, **payload}),
                    "now",
                    "later",
                ),
            )

        cache(
            "musicbrainz",
            "release",
            "mb-release",
            "",
            {
                "title": "new world",
                "albumArtist": "Aiobahn",
                "artists": credits,
                "contributingArtists": credits,
                "images": [],
            },
        )
        cache(
            "lastfm",
            "release",
            "lastfm-release",
            "en",
            {
                "title": "new world",
                "albumArtist": "Aiobahn",
                "artists": [{"name": "Aiobahn"}],
                "contributingArtists": [{"name": "Aiobahn"}],
                "images": [],
            },
        )

        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["en", "ja"]),
        ):
            value = MetadataReadService(self.db).resolve_raw(
                "release",
                [
                    {"provider": "musicbrainz", "id": "mb-release"},
                    {"provider": "lastfm", "id": "lastfm-release"},
                ],
                "en",
            )

        self.assertEqual(value["artists"], credits)
        self.assertEqual(value["contributingArtists"], credits)

        merged, changed = merge_music_projection_fallback(
            {"artists": credits, "contributingArtists": credits},
            {
                "artists": [{"name": "Aiobahn"}],
                "contributingArtists": [{"name": "Aiobahn"}],
            },
        )
        self.assertFalse(changed)
        self.assertEqual(merged["artists"], credits)
        self.assertEqual(merged["contributingArtists"], credits)

    def test_music_neutral_artwork_is_public_for_a_localized_request(self):
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "artist.webp"
            image_path.write_bytes(b"ready")
            self.db.execute(
                "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,local_path TEXT,fetched_at TEXT,blur_hash TEXT)"
            )
            self.db.execute(
                "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
                (
                    "musicbrainz",
                    "artist",
                    "mb-artist",
                    "",
                    json.dumps(
                        {
                            "_imageLanguageSchema": 3,
                            "title": "Artist",
                            "images": [
                                {
                                    "type": "Primary",
                                    "url": "https://coverartarchive.org/artist.webp",
                                    "language": None,
                                    "provider": "musicbrainz",
                                }
                            ],
                        }
                    ),
                    "now",
                    "later",
                ),
            )
            self.db.execute(
                "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "musicbrainz",
                    "artist",
                    "mb-artist",
                    "",
                    "Primary",
                    "https://coverartarchive.org/artist.webp",
                    str(image_path),
                    "now",
                    "blur",
                ),
            )

            with patch(
                "app.metadata_services.MetadataLanguageSettings",
                return_value=_Settings(["en", "ja"]),
            ):
                value = MetadataReadService(self.db).resolve_public(
                    "artist-entity",
                    "artist",
                    [{"provider": "musicbrainz", "id": "mb-artist"}],
                    "ja",
                )

        self.assertIn("Primary", value["metadata"]["images"])
        self.assertEqual(value["metadata"]["images"]["Primary"]["language"], None)

    def test_music_cache_repair_is_deduplicated_and_cache_only(self):
        payload = {
            "_imageLanguageSchema": 3,
            "title": "Artist",
            "images": [
                {
                    "type": "Primary",
                    "url": "https://lastfm-img.freetls.fastly.net/artist.jpg",
                    "language": None,
                }
            ],
        }
        self.db.execute(
            "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
            (
                "lastfm",
                "artist",
                "lastfm-artist",
                "en",
                json.dumps(payload),
                "now",
                "later",
            ),
        )
        executor = MetadataAssetExecutor(max_workers=1)
        cache = MagicMock()
        service = MetadataReadService(self.db, cache=cache)
        calls = []
        with (
            patch("app.metadata_services.asset_executor", executor),
            patch.object(
                service,
                "_repair_cached_music",
                side_effect=lambda *_args: calls.append(1),
            ),
        ):
            service.schedule_music_cache_repair(
                "artist-entity",
                "artist",
                [{"provider": "lastfm", "id": "lastfm-artist"}],
                projection_changed=True,
                projection_has_artwork=False,
            )
            service.schedule_music_cache_repair(
                "artist-entity",
                "artist",
                [{"provider": "lastfm", "id": "lastfm-artist"}],
                projection_changed=True,
                projection_has_artwork=False,
            )
            executor.drain(5)
        executor.shutdown()

        self.assertEqual(calls, [1])

    def test_cached_music_repair_reprojects_all_locales_and_retries_assets(self):
        for statement in (
            "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT)",
            "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,identifier_type TEXT,provider_id TEXT,is_primary INTEGER)",
            "CREATE TABLE catalog_search(entity_id TEXT,library_id TEXT,locale TEXT,title TEXT)",
            "CREATE TABLE catalog_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,PRIMARY KEY(gram,entity_id,locale))",
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER,PRIMARY KEY(entity_id,locale))",
            "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,local_path TEXT,fetched_at TEXT,blur_hash TEXT)",
        ):
            self.db.execute(statement)
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?)",
            ("artist-entity", "library", None, "artist"),
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            ("artist-entity", "musicbrainz", "artist", "mb-artist", 1),
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            ("artist-entity", "lastfm", "artist", "lastfm-artist", 0),
        )
        neutral = {
            "_imageLanguageSchema": 3,
            "title": "Neutral artist",
            "images": [],
        }
        japanese = {
            "_imageLanguageSchema": 3,
            "overview": "Read more on Last.fm",
            "images": [
                {
                    "type": "Primary",
                    "url": "https://lastfm-img.freetls.fastly.net/artist.jpg",
                    "language": None,
                }
            ],
        }
        english = {
            "_imageLanguageSchema": 3,
            "overview": "English biography",
            "images": [],
        }
        for provider, provider_id, locale, payload in (
            ("musicbrainz", "mb-artist", "", neutral),
            ("lastfm", "lastfm-artist", "ja", japanese),
            ("lastfm", "lastfm-artist", "en", english),
        ):
            self.db.execute(
                "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
                (
                    provider,
                    "artist",
                    provider_id,
                    locale,
                    json.dumps(payload),
                    "now",
                    "later",
                ),
            )

        cache = MetadataCache.__new__(MetadataCache)
        cache.db = self.db
        image_ingest = MagicMock()
        documents = (
            ("musicbrainz", "mb-artist", {"": neutral}),
            ("lastfm", "lastfm-artist", {"ja": japanese, "en": english}),
        )
        with (
            patch(
                "app.metadata_services.MetadataLanguageSettings",
                return_value=_Settings(["en", "ja"]),
            ),
            patch(
                "app.metadata_services.MetadataImageIngestService",
                return_value=image_ingest,
            ),
        ):
            MetadataReadService._repair_cached_music(
                cache, "artist-entity", "artist", documents
            )

        rows = self.db.read_execute(
            "SELECT locale,payload FROM catalog_item_projection "
            "WHERE entity_id=? ORDER BY locale",
            ("artist-entity",),
        )
        projected = {locale: json.loads(payload) for locale, payload in rows}
        self.assertEqual(
            {locale: value["overview"] for locale, value in projected.items()},
            {"en": "English biography", "ja": "English biography"},
        )
        self.assertEqual(
            {locale: value["title"] for locale, value in projected.items()},
            {"en": "Neutral artist", "ja": "Neutral artist"},
        )
        self.assertEqual(image_ingest.ingest_documents.call_count, 2)
        calls = image_ingest.ingest_documents.call_args_list
        self.assertEqual(calls[0].args[0:3], ("musicbrainz", "artist", "mb-artist"))
        self.assertEqual(calls[0].args[3], {"": neutral})
        self.assertEqual(calls[1].args[0:3], ("lastfm", "artist", "lastfm-artist"))
        self.assertEqual(set(calls[1].args[3]), {"en", "ja"})

    def test_only_recognized_public_provider_image_hosts_are_accepted(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "app.metadata_services.socket.getaddrinfo",
                return_value=[(None, None, None, None, ("8.8.8.8", 443))],
            ),
        ):
            validate = MetadataImageIngestService._validate_provider_url
            for host in (
                "image.tmdb.org",
                "artworks.thetvdb.com",
                "coverartarchive.org",
                "ia801.example.archive.org",
            ):
                validate("https://" + host + "/poster.jpg")
            for url in (
                "https://lastfm-img.freetls.fastly.net/artist.jpg",
                "https://unrelated.example/artist.jpg",
                "https://image.tmdb.org.example.org/a",
                "https://token@image.tmdb.org/a",
                "http://image.tmdb.org/a",
                "https://image.tmdb.org:8443/a",
            ):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    validate(url)
            with (
                patch(
                    "app.metadata_services.socket.getaddrinfo",
                    return_value=[(None, None, None, None, ("127.0.0.1", 443))],
                ),
                self.assertRaises(ValueError),
            ):
                validate("https://image.tmdb.org/a")

    def test_neutral_image_writes_use_one_non_null_identity(self):
        self.db.execute(
            "CREATE TABLE metadata_images("
            "provider TEXT NOT NULL,entity_type TEXT NOT NULL,provider_id TEXT NOT NULL,"
            "locale TEXT NOT NULL DEFAULT '',image_type TEXT NOT NULL,image_url TEXT NOT NULL,"
            "blur_hash TEXT,local_path TEXT,fetched_at TEXT,expires_at TEXT,"
            "PRIMARY KEY(provider,entity_type,provider_id,locale,image_type,image_url))"
        )
        cache = MetadataCache.__new__(MetadataCache)
        cache.db = self.db
        record = (
            "tmdb",
            "movie",
            "10",
            None,
            "Primary",
            "https://images.example/poster.jpg",
            "blurhash",
            "/cache/poster.webp",
        )
        cache.put_images([record])
        cache.put_images([record])
        self.assertEqual(
            self.db.read_execute("SELECT locale,COUNT(*) FROM metadata_images"),
            [("", 1)],
        )

    def test_asset_executor_clamps_worker_limits(self):
        zero = MetadataAssetExecutor(max_workers=0)
        oversized = MetadataAssetExecutor(max_workers=99)
        try:
            self.assertEqual(zero.max_workers, 1)
            self.assertEqual(oversized.max_workers, 64)
        finally:
            zero.shutdown()
            oversized.shutdown()

    def test_asset_executor_does_not_wait_for_metadata_fetch_quiet_period(self):
        executor = MetadataAssetExecutor(max_workers=1)
        started = threading.Event()
        try:
            with metadata_fetch_activity():
                executor.submit(("tmdb", "movie", "10", "en", "digest"), started.set)
                self.assertTrue(started.wait(1))
        finally:
            executor.shutdown()

    def test_cached_document_reprojects_after_provider_identity_is_attached(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                cached_path = Path(directory) / "movie.webp"
                cached_path.write_bytes(b"cached")
                database.execute(
                    "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT)"
                )
                database.execute(
                    "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,provider_id TEXT,is_primary INTEGER NOT NULL DEFAULT 0)"
                )
                database.execute(
                    "CREATE TABLE catalog_search(entity_id TEXT,library_id TEXT,locale TEXT,title TEXT)"
                )
                database.execute(
                    "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER,PRIMARY KEY(entity_id,locale))"
                )
                database.execute(
                    "CREATE TABLE catalog_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,PRIMARY KEY(gram,entity_id,locale))"
                )
                database.execute(
                    "CREATE TABLE catalog_item_genres(entity_id TEXT,locale TEXT,genre_key TEXT,genre_name TEXT,PRIMARY KEY(entity_id,locale,genre_key))"
                )
                database.execute(
                    "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,blur_hash TEXT,local_path TEXT,fetched_at TEXT,expires_at TEXT,PRIMARY KEY(provider,entity_type,provider_id,locale,image_type,image_url))"
                )
                database.execute(
                    "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        "tmdb",
                        "movie",
                        "1",
                        "en",
                        "Primary",
                        "https://images.example/movie.jpg",
                        "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
                        str(cached_path),
                        "now",
                        "later",
                    ),
                )
                database.execute(
                    "INSERT INTO library_entities VALUES('movie','library',NULL,'movie')"
                )
                database.execute(
                    "INSERT INTO entity_provider_ids(entity_id,provider,provider_id,is_primary) VALUES('movie','tmdb','1',1)"
                )
                fetcher = _BulkFetcher()
                fetcher.cache = type("Cache", (), {"db": database})()
                ingest = MetadataIngestService(
                    fetcher,
                    _Settings(["en"]),
                    background_assets=False,
                )

                ingest.ingest_document(
                    "tmdb",
                    "movie",
                    "1",
                    "en",
                    {
                        "title": "Cached Movie",
                        "overview": "Cached overview",
                        "description": "Cached description",
                        "trailers": [
                            {
                                "url": "https://www.youtube.com/watch?v=cached-trailer",
                                "site": "YouTube",
                                "key": "cached-trailer",
                                "language": "en",
                            }
                        ],
                        "images": [
                            {
                                "type": "Primary",
                                "language": "en",
                                "url": "https://images.example/movie.jpg",
                            }
                        ],
                    },
                )

                projected = database.execute(
                    "SELECT payload FROM catalog_item_projection WHERE entity_id='movie' AND locale='en'"
                )
                value = json.loads(projected[0][0])
                self.assertEqual(value["title"], "Cached Movie")
                self.assertEqual(value["overview"], "Cached overview")
                self.assertEqual(value["description"], "Cached description")
                self.assertEqual(
                    value["trailers"][0]["url"],
                    "https://www.youtube.com/watch?v=cached-trailer",
                )
                self.assertEqual(value["_catalogItemProjectionSchema"], 2)
                self.assertRegex(
                    value["images"]["Primary"]["url"],
                    r"^/api/catalog/items/movie/images/Primary\?language=en&v=[0-9a-f]{12}$",
                )
                self.assertEqual(
                    value["images"]["Primary"]["blurHash"],
                    "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
                )
            finally:
                database.close()

    def test_image_ingest_reprojects_cached_hash_and_keeps_logo_hash_free(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                database.execute(
                    "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT)"
                )
                database.execute(
                    "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,provider_id TEXT,is_primary INTEGER NOT NULL DEFAULT 0)"
                )
                database.execute(
                    "CREATE TABLE catalog_search(entity_id TEXT,library_id TEXT,locale TEXT,title TEXT)"
                )
                database.execute(
                    "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER,PRIMARY KEY(entity_id,locale))"
                )
                database.execute(
                    "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,blur_hash TEXT,local_path TEXT,fetched_at TEXT,expires_at TEXT,PRIMARY KEY(provider,entity_type,provider_id,locale,image_type,image_url))"
                )
                database.execute(
                    "INSERT INTO library_entities VALUES('movie','library',NULL,'movie')"
                )
                database.execute(
                    "INSERT INTO entity_provider_ids(entity_id,provider,provider_id,is_primary) VALUES('movie','tmdb','1',1)"
                )
                database.execute(
                    "CREATE TABLE catalog_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,PRIMARY KEY(gram,entity_id,locale))"
                )
                database.execute(
                    "CREATE TABLE catalog_item_genres(entity_id TEXT,locale TEXT,genre_key TEXT,genre_name TEXT,PRIMARY KEY(entity_id,locale,genre_key))"
                )
                database.execute(
                    "INSERT INTO catalog_item_projection(entity_id,locale,payload) VALUES(?,?,?)",
                    ("movie", "en", json.dumps({"images": {}})),
                )
                cache = MetadataCache.__new__(MetadataCache)
                cache.db = database
                image_ingest = MetadataImageIngestService(
                    cache,
                    directory,
                    downloader=lambda url: b"image-data",
                    encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                    hasher=lambda target: "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
                )
                image_ingest.ingest(
                    "tmdb",
                    "movie",
                    "1",
                    "en",
                    {
                        "images": [
                            {
                                "type": "Primary",
                                "language": "en",
                                "url": "https://images.example/movie.jpg",
                            },
                            {
                                "type": "Logo",
                                "language": "en",
                                "url": "https://images.example/movie-logo.png",
                            },
                        ]
                    },
                )
                value = json.loads(
                    database.execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id='movie' AND locale='en'"
                    )[0][0]
                )
                self.assertEqual(
                    value["images"]["Primary"]["blurHash"],
                    "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
                )
                self.assertNotIn("blurHash", value["images"]["Logo"])
            finally:
                database.close()

    def test_background_image_completion_uses_artwork_only_projection(self):
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_artwork_selection("
            "entity_id TEXT,locale TEXT,image_type TEXT,provider TEXT,"
            "local_path TEXT,blur_hash TEXT,version TEXT)"
        )
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                SimpleNamespace(db=self.db),
                directory,
                downloader=lambda _url: b"image-data",
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda _target: "blur",
            )
            with (
                patch.object(MetadataSearchProjection, "project") as project,
                patch.object(
                    MetadataSearchProjection, "reproject_entity_artwork"
                ) as reproject,
            ):
                image_ingest.ingest_documents(
                    "tmdb",
                    "movie",
                    "1",
                    {"en": {"images": []}},
                    target_entity_id="movie-1",
                )

            project.assert_not_called()
            reproject.assert_called_once_with("movie-1")

    def test_upgrade_image_completion_can_skip_projection_until_root_batch(self):
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_artwork_selection("
            "entity_id TEXT,locale TEXT,image_type TEXT,provider TEXT,"
            "local_path TEXT,blur_hash TEXT,version TEXT)"
        )
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                SimpleNamespace(db=self.db),
                directory,
                downloader=lambda _url: b"image-data",
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda _target: "blur",
            )
            with (
                patch.object(MetadataSearchProjection, "project") as project,
                patch.object(
                    MetadataSearchProjection, "reproject_entity_artwork"
                ) as reproject,
            ):
                image_ingest.ingest_documents(
                    "tmdb",
                    "movie",
                    "1",
                    {"en": {"images": []}},
                    target_entity_id="movie-1",
                    project=False,
                )

            project.assert_not_called()
            reproject.assert_not_called()

    def test_concurrent_projection_preparation_merges_after_writer_recheck(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                database.execute(
                    "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT)"
                )
                database.execute(
                    "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,provider_id TEXT,is_primary INTEGER NOT NULL DEFAULT 0)"
                )
                database.execute(
                    "CREATE TABLE catalog_search(entity_id TEXT,library_id TEXT,locale TEXT,title TEXT)"
                )
                database.execute(
                    "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER,PRIMARY KEY(entity_id,locale))"
                )
                database.execute(
                    "CREATE TABLE catalog_search_grams(gram TEXT,entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,PRIMARY KEY(gram,entity_id,locale))"
                )
                database.execute(
                    "CREATE TABLE catalog_item_genres(entity_id TEXT,locale TEXT,genre_key TEXT,genre_name TEXT,PRIMARY KEY(entity_id,locale,genre_key))"
                )
                database.execute(
                    "INSERT INTO library_entities VALUES('movie','library',NULL,'movie')"
                )
                database.execute(
                    "INSERT INTO entity_provider_ids(entity_id,provider,provider_id,is_primary) VALUES('movie','tmdb','1',1)"
                )
                database.execute(
                    "INSERT INTO entity_provider_ids(entity_id,provider,provider_id,is_primary) VALUES('movie','tvdb','2',0)"
                )
                barrier = threading.Barrier(2)
                calls = 0
                calls_lock = threading.Lock()
                from app.catalog_read_model import normalize_search_text

                def synchronized_normalize(value):
                    nonlocal calls
                    with calls_lock:
                        calls += 1
                        should_wait = calls <= 2
                    if should_wait:
                        barrier.wait(2)
                    return normalize_search_text(value)

                errors = []

                def project(provider, provider_id, payload):
                    try:
                        MetadataSearchProjection(database).project(
                            provider, "movie", provider_id, "en", payload
                        )
                    except Exception as error:
                        errors.append(error)

                with patch(
                    "app.catalog_read_model.normalize_search_text",
                    side_effect=synchronized_normalize,
                ):
                    workers = [
                        threading.Thread(
                            target=project,
                            args=("tmdb", "1", {"title": "Movie"}),
                        ),
                        threading.Thread(
                            target=project,
                            args=("tvdb", "2", {"genres": ["Drama"]}),
                        ),
                    ]
                    for worker in workers:
                        worker.start()
                    for worker in workers:
                        worker.join(3)

                self.assertEqual(errors, [])
                self.assertFalse(any(worker.is_alive() for worker in workers))
                projected = json.loads(
                    database.execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id='movie' AND locale='en'"
                    )[0][0]
                )
                self.assertEqual(projected["title"], "Movie")
                self.assertEqual(projected["genres"], ["Drama"])
            finally:
                database.close()

    def _cache(self, locale, payload):
        payload = {"_imageLanguageSchema": 3, **payload}
        self.db.execute(
            "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
            ("tmdb", "movie", "10", locale, json.dumps(payload), "now", "later"),
        )

    def test_read_fallback_is_field_level_and_does_not_use_arbitrary_locale(self):
        self._cache(
            "ja",
            {
                "title": "Japanese",
                "originalLanguage": "ja",
                "images": [
                    {
                        "type": "Primary",
                        "url": "neutral.jpg",
                        "language": None,
                        "provider": "tmdb",
                    }
                ],
            },
        )
        self._cache("en", {"overview": "English overview", "originalLanguage": "ja"})
        self._cache("de", {"title": "German only"})
        service = MetadataReadService(self.db)
        value = service.resolve_raw("movie", [{"provider": "tmdb", "id": "10"}], "ja")
        self.assertEqual(value["title"], "Japanese")
        self.assertEqual(value["overview"], "English overview")
        self.assertEqual(value["images"][0]["url"], "neutral.jpg")

    def test_read_preserves_music_release_types(self):
        self.db.execute(
            "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
            (
                "musicbrainz",
                "release",
                "release-1",
                "",
                json.dumps(
                    {
                        "_imageLanguageSchema": 3,
                        "albumType": "EP",
                        "albumSecondaryTypes": ["Live", "Remix"],
                    }
                ),
                "now",
                "later",
            ),
        )
        with patch(
            "app.metadata_services.MetadataLanguageSettings",
            return_value=_Settings(["en"]),
        ):
            value = MetadataReadService(self.db).resolve_raw(
                "release",
                [{"provider": "musicbrainz", "id": "release-1"}],
                "en",
            )

        self.assertEqual(value["albumType"], "EP")
        self.assertEqual(value["albumSecondaryTypes"], ["Live", "Remix"])

    def test_read_fallback_ignores_language_code_overview_placeholders(self):
        self._cache(
            "ja", {"title": "Japanese", "overview": "eng", "originalLanguage": "ja"}
        )
        self._cache("en", {"overview": "English overview", "originalLanguage": "ja"})
        service = MetadataReadService(self.db)
        value = service.resolve_raw("movie", [{"provider": "tmdb", "id": "10"}], "ja")
        self.assertEqual(value["overview"], "English overview")

    def test_english_is_optional_and_original_is_only_used_when_cached(self):
        self._cache("ja", {"title": "Japanese", "originalLanguage": "ja"})
        service = MetadataReadService(self.db)
        value = service.resolve_raw("movie", [{"provider": "tmdb", "id": "10"}], "fr")
        self.assertEqual(value["title"], "Japanese")

    def test_public_artwork_exposes_the_matching_cached_blurhash(self):
        self.db.execute(
            "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,blur_hash TEXT,fetched_at TEXT)"
        )
        self._cache(
            "en",
            {
                "images": [
                    {
                        "type": "Primary",
                        "url": "poster.jpg",
                        "language": "en",
                        "provider": "tmdb",
                    }
                ]
            },
        )
        self.db.execute(
            "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?)",
            (
                "tmdb",
                "movie",
                "10",
                "en",
                "Primary",
                "poster.jpg",
                "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
                "now",
            ),
        )

        value = MetadataReadService(self.db).resolve_public(
            "movie", "movie", [{"provider": "tmdb", "id": "10"}], "en"
        )

        self.assertEqual(
            value["metadata"]["images"]["Primary"]["blurHash"],
            "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
        )

    def test_public_artwork_does_not_cache_empty_selection(self):
        service = MetadataReadService(self.db)
        service.resolve_raw = MagicMock(
            side_effect=[
                {"images": [], "originalLanguage": "en"},
                {"images": [{"type": "Primary", "url": "poster.jpg"}]},
            ]
        )

        def ready_artwork(
            _entity_type,
            _provider_ids,
            _images,
            _requested,
            image_type,
            *_args,
            **_kwargs,
        ):
            if image_type == "Primary" and service.resolve_raw.call_count > 1:
                return {
                    "provider": "tmdb",
                    "url": "poster.jpg",
                    "language": "en",
                }
            return None

        service.ready_artwork = MagicMock(side_effect=ready_artwork)
        provider_ids = [{"provider": "tmdb", "id": "10"}]

        first = service.resolve_public("entity", "movie", provider_ids, "en")
        second = service.resolve_public("entity", "movie", provider_ids, "en")

        self.assertEqual(first["metadata"]["images"], {})
        self.assertEqual(
            second["metadata"]["images"]["Primary"]["url"],
            "/api/catalog/items/entity/images/Primary?language=en",
        )
        self.assertEqual(service.resolve_raw.call_count, 2)

    def test_original_language_provider_codes_match_canonical_cache_locales(self):
        self._cache("en", {"title": "English", "originalLanguage": "eng"})
        service = MetadataReadService(self.db)
        value = service.resolve_raw("movie", [{"provider": "tmdb", "id": "10"}], "fr")
        self.assertEqual(value["title"], "English")

    def test_ingest_fetches_only_configured_locales(self):
        fetcher = _Fetcher()
        ingest = MetadataIngestService(fetcher, _Settings(["ja", "de"]))
        ingest.ingest("tmdb", "movie", "10")
        self.assertEqual([call[3] for call in fetcher.calls], ["ja", "de"])
        self.assertNotIn("en", [call[3] for call in fetcher.calls])
        self.assertNotIn("original", [call[3] for call in fetcher.calls])

    def test_ingest_batches_all_configured_locales(self):
        fetcher = _BulkFetcher()
        ingest = MetadataIngestService(fetcher, _Settings(["en", "ja", "zh-TW"]))

        values = ingest.ingest("tmdb", "movie", "10")

        self.assertEqual(len(fetcher.bulk_calls), 1)
        self.assertEqual(fetcher.bulk_calls[0][3], ("en", "ja", "zh-TW"))
        self.assertEqual([value["title"] for value in values], ["en", "ja", "zh-TW"])

    def test_ingest_projects_a_fresh_document_once(self):
        fetcher = _ProjectAwareFetcher()
        ingest = MetadataIngestService(fetcher, _Settings(["en"]))

        with patch("app.metadata_services.MetadataSearchProjection.project") as project:
            ingest.ingest_locales(
                "tmdb",
                "movie",
                "movie-1",
                ["en"],
                target_entity_id="entity-1",
            )

        self.assertEqual(fetcher.project_flags, [False])
        project.assert_called_once()

    def test_ingest_skips_complete_duplicate_projection(self):
        fetcher = _ProjectAwareFetcher()
        ingest = MetadataIngestService(fetcher, _Settings(["en"]))
        ingest._projection_is_complete = MagicMock(return_value=True)
        document = {"title": "Cached", "images": []}

        with patch("app.metadata_services.MetadataSearchProjection.project") as project:
            ingest.ingest_document(
                "tmdb",
                "movie",
                "movie-1",
                "en",
                document,
                target_entity_id="entity-1",
            )
            ingest.ingest_document(
                "tmdb",
                "movie",
                "movie-1",
                "en",
                document,
                target_entity_id="entity-1",
            )

        project.assert_called_once()
        ingest._projection_is_complete.assert_called_once_with(
            fetcher.cache.db, "entity-1", "en", document
        )

    def test_musicbrainz_ingest_fetches_one_neutral_document_for_all_catalog_locales(
        self,
    ):
        fetcher = _BulkFetcher()
        ingest = MetadataIngestService(fetcher, _Settings(["en", "ja", "zh-TW"]))

        values = ingest.ingest_locales(
            "musicbrainz", "release", "release-id", ["en", "ja", "zh-TW"]
        )

        self.assertEqual(fetcher.bulk_calls[0][3], ("",))
        self.assertEqual(set(values), {"en", "ja", "zh-TW"})
        self.assertEqual({value["title"] for value in values.values()}, {""})

    def test_ingest_locale_rejects_unconfigured_language(self):
        fetcher = _Fetcher()
        ingest = MetadataIngestService(fetcher, _Settings(["ja"]))
        with self.assertRaises(ValueError):
            ingest.ingest_locale("tmdb", "movie", "10", "en")
        self.assertEqual(fetcher.calls, [])

    def test_ingest_downloads_all_configured_locale_images(self):
        cache = _ImageCache(self.db)
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                cache,
                directory,
                downloader=lambda url: b"image-data",
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda target: "hash",
            )
            ingest = MetadataIngestService(
                _Fetcher(),
                _Settings(["ja", "de"]),
                image_ingest=image_ingest,
                background_assets=False,
            )
            ingest.ingest("tmdb", "movie", "10")

            self.assertEqual(len(cache.rows), 2)
            self.assertTrue(
                all(value[-1] and Path(value[-1]).is_file() for value in cache.rows)
            )
            self.assertTrue(
                all(str(value[-1]).endswith(".webp") for value in cache.rows)
            )

    def test_music_artwork_readiness_checks_files_rows_and_selection(self):
        self.db.execute(
            "CREATE TABLE metadata_images("
            "provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,"
            "image_type TEXT,image_url TEXT,blur_hash TEXT,local_path TEXT,"
            "fetched_at TEXT,expires_at TEXT,"
            "PRIMARY KEY(provider,entity_type,provider_id,locale,image_type,image_url))"
        )
        self.db.execute(
            "CREATE TABLE catalog_artwork_selection("
            "entity_id TEXT,locale TEXT,image_type TEXT,provider TEXT,"
            "local_path TEXT,blur_hash TEXT,version TEXT,updated_at TEXT,"
            "PRIMARY KEY(entity_id,locale,image_type))"
        )
        url = "https://images.example/album.jpg"
        document = {"images": [{"type": "Primary", "url": url}]}
        with tempfile.TemporaryDirectory() as directory:
            cache = SimpleNamespace(db=self.db)
            image_ingest = MetadataImageIngestService(cache, directory)
            target = image_ingest._target(url)
            target.write_bytes(b"webp")
            self.db.execute(
                "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    "musicbrainz",
                    "release",
                    "release-1",
                    "",
                    "Primary",
                    url,
                    "blur",
                    str(target),
                    "now",
                    "later",
                ),
            )
            self.db.execute(
                "INSERT INTO catalog_artwork_selection VALUES(?,?,?,?,?,?,?,?)",
                (
                    "release-entity",
                    "en",
                    "Primary",
                    "musicbrainz",
                    str(target),
                    "blur",
                    "version",
                    "now",
                ),
            )

            with patch(
                "app.metadata_services.MetadataLanguageSettings",
                return_value=_Settings(["en"]),
            ):
                self.assertTrue(
                    image_ingest.documents_are_current(
                        "musicbrainz",
                        "release",
                        "release-1",
                        {"": document},
                        complete_batch=True,
                        catalog_locales=["en"],
                        target_entity_id="release-entity",
                    )
                )
                self.assertFalse(
                    image_ingest.documents_are_current(
                        "musicbrainz",
                        "release",
                        "release-1",
                        {"": {"images": []}},
                        complete_batch=True,
                        catalog_locales=["en"],
                        target_entity_id="release-entity",
                    )
                )
                self.assertFalse(
                    image_ingest.documents_are_current(
                        "musicbrainz",
                        "release",
                        "release-1",
                        {
                            "": {
                                "images": [
                                    {
                                        "type": "Primary",
                                        "url": "https://images.example/new.jpg",
                                    }
                                ]
                            }
                        },
                        complete_batch=True,
                        catalog_locales=["en"],
                        target_entity_id="release-entity",
                    )
                )
                target.unlink()
                self.assertFalse(
                    image_ingest.documents_are_current(
                        "musicbrainz",
                        "release",
                        "release-1",
                        {"": document},
                        complete_batch=True,
                        catalog_locales=["en"],
                        target_entity_id="release-entity",
                    )
                )

    def test_single_locale_refresh_removes_replaced_cached_artwork(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                database.execute(
                    "CREATE TABLE metadata_images(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,image_type TEXT,image_url TEXT,blur_hash TEXT,local_path TEXT,fetched_at TEXT,expires_at TEXT,PRIMARY KEY(provider,entity_type,provider_id,locale,image_type,image_url))"
                )
                old_path = Path(directory) / "old.webp"
                old_path.write_bytes(b"old")
                old_url = "https://images.example/old.jpg"
                new_url = "https://images.example/new.jpg"
                database.execute(
                    "INSERT INTO metadata_images VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        "tmdb",
                        "movie",
                        "10",
                        "en",
                        "Primary",
                        old_url,
                        "old-hash",
                        str(old_path),
                        "now",
                        "later",
                    ),
                )
                cache = MetadataCache.__new__(MetadataCache)
                cache.db = database
                fetcher = MagicMock()
                fetcher.cache = cache
                fetcher.fetch_locales.return_value = {
                    "en": {
                        "images": [
                            {
                                "type": "Primary",
                                "language": "en",
                                "url": new_url,
                            }
                        ]
                    }
                }
                image_ingest = MetadataImageIngestService(
                    cache,
                    directory,
                    downloader=lambda url: b"new-image",
                    encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                    hasher=lambda target: "new-hash",
                )
                ingest = MetadataIngestService(
                    fetcher,
                    _Settings(["en"]),
                    image_ingest=image_ingest,
                    background_assets=False,
                )
                with patch.object(MetadataSearchProjection, "project"):
                    ingest.ingest_locales("tmdb", "movie", "10", ["en"])

                rows = database.execute(
                    "SELECT image_url,local_path FROM metadata_images WHERE provider=? AND entity_type=? AND provider_id=? AND image_type=?",
                    ("tmdb", "movie", "10", "Primary"),
                )
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0], new_url)
                self.assertTrue(Path(rows[0][1]).is_file())
                self.assertFalse(old_path.exists())
            finally:
                database.close()

    def test_partial_locale_refresh_keeps_multilocale_artwork_non_destructive(self):
        image_ingest = MagicMock()
        ingest = MetadataIngestService(
            _Fetcher(),
            _Settings(["en", "ja"]),
            image_ingest=image_ingest,
            background_assets=False,
        )

        ingest.ingest_locale("tmdb", "movie", "10", "en")

        image_ingest.ingest.assert_called_once_with(
            "tmdb",
            "movie",
            "10",
            "en",
            {
                "title": "en",
                "images": [
                    {
                        "type": "Primary",
                        "url": "https://images.example/en.jpg",
                        "language": "en",
                    }
                ],
            },
            force=False,
            complete_batch=False,
        )

    def test_image_ingest_materializes_only_the_first_provider_candidate(self):
        cache = _ImageCache(self.db)
        downloads = []
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                cache,
                directory,
                downloader=lambda url: downloads.append(url) or b"image-data",
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda target: "hash",
            )
            result = image_ingest.ingest(
                "tmdb",
                "movie",
                "10",
                "en",
                {
                    "images": [
                        {
                            "type": "Primary",
                            "url": "https://images.example/first.jpg",
                            "language": "en",
                            "score": 0,
                        },
                        {
                            "type": "Primary",
                            "url": "https://images.example/second.jpg",
                            "language": "en",
                            "score": 100,
                        },
                    ]
                },
            )

        self.assertEqual(downloads, ["https://images.example/first.jpg"])
        self.assertEqual(result, {"ready": 1, "failed": 0, "skipped": 0})
        self.assertEqual(len(cache.rows), 1)

    def test_batch_image_ingest_deduplicates_a_shared_winner_across_locales(self):
        cache = _ImageCache(self.db)
        downloads = []
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                cache,
                directory,
                downloader=lambda url: downloads.append(url) or b"image-data",
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda target: "hash",
            )
            image_ingest.ingest_documents(
                "tmdb",
                "movie",
                "10",
                {
                    "en": {
                        "images": [
                            {
                                "type": "Primary",
                                "url": "https://images.example/shared.jpg",
                                "language": "en",
                            }
                        ]
                    },
                    "en-US": {
                        "images": [
                            {
                                "type": "Primary",
                                "url": "https://images.example/shared.jpg",
                                "language": "en",
                            }
                        ]
                    },
                },
            )

        self.assertEqual(downloads, ["https://images.example/shared.jpg"])
        self.assertEqual(len(cache.rows), 2)

    def test_image_download_failure_requeues_completed_video_and_music_metadata(self):
        self.db.execute(
            "CREATE TABLE metadata_missing_state("
            "provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,"
            "state TEXT,attempts INTEGER,next_attempt_at TEXT,source_job_id TEXT,"
            "error TEXT,created_at TEXT,updated_at TEXT,"
            "PRIMARY KEY(provider,entity_type,provider_id,locale))"
        )
        for provider, entity_type, locale in (
            ("tmdb", "movie", "en"),
            ("tvdb", "episode", "en"),
            ("musicbrainz", "release", ""),
            ("lastfm", "track", "en"),
        ):
            with (
                self.subTest(provider=provider),
                tempfile.TemporaryDirectory() as directory,
            ):
                self.db.execute(
                    "INSERT INTO metadata_missing_state("
                    "provider,entity_type,provider_id,locale,state,attempts) "
                    "VALUES(?,?,?,?,'completed',3)",
                    (provider, entity_type, "10", locale),
                )
                image_ingest = MetadataImageIngestService(
                    _ImageCache(self.db), directory
                )
                with patch.object(
                    image_ingest, "_download", side_effect=OSError("offline")
                ):
                    result = image_ingest.ingest(
                        provider,
                        entity_type,
                        "10",
                        locale,
                        {
                            "images": [
                                {
                                    "type": "Primary",
                                    "url": "https://images.example/poster.jpg",
                                }
                            ]
                        },
                        project=False,
                    )
                self.assertEqual(result["failed"], 0 if provider == "lastfm" else 1)
                self.assertEqual(
                    self.db.execute(
                        "SELECT state,attempts FROM metadata_missing_state "
                        "WHERE provider=? AND entity_type=? AND provider_id=? AND locale=?",
                        (provider, entity_type, "10", locale),
                    ),
                    [("completed", 3)] if provider == "lastfm" else [("queued", 0)],
                )

    def test_image_ingest_tries_only_one_native_fallback_after_winner_failure(self):
        cache = _ImageCache(self.db)
        downloads = []

        def downloader(url):
            downloads.append(url)
            if url.endswith("first.jpg"):
                raise RuntimeError("winner unavailable")
            return b"image-data"

        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                cache,
                directory,
                downloader=downloader,
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda target: "hash",
            )
            result = image_ingest.ingest(
                "tmdb",
                "movie",
                "10",
                "en",
                {
                    "images": [
                        {
                            "type": "Primary",
                            "url": "https://images.example/first.jpg",
                            "language": "en",
                        },
                        {
                            "type": "Primary",
                            "url": "https://images.example/second.jpg",
                            "language": "en",
                        },
                        {
                            "type": "Primary",
                            "url": "https://images.example/third.jpg",
                            "language": "en",
                        },
                    ]
                },
            )

        self.assertEqual(
            downloads,
            [
                "https://images.example/first.jpg",
                "https://images.example/second.jpg",
            ],
        )
        self.assertEqual(result, {"ready": 1, "failed": 1, "skipped": 0})

    @staticmethod
    def test_forced_ingest_redownloads_existing_artwork_and_portraits():
        fetcher = _BulkFetcher()
        image_ingest = MagicMock()
        credit_ingest = MagicMock()
        ingest = MetadataIngestService(
            fetcher,
            _Settings(["en"]),
            image_ingest=image_ingest,
            credit_ingest=credit_ingest,
            background_assets=False,
        )

        ingest.ingest_locales("tmdb", "movie", "10", ["en"], force=True)

        image_ingest.ingest.assert_called_once_with(
            "tmdb",
            "movie",
            "10",
            "en",
            {"title": "en", "images": []},
            force=True,
            complete_batch=True,
        )
        credit_ingest.ingest.assert_called_once_with(
            "tmdb",
            "movie",
            "10",
            "en",
            {"title": "en", "images": []},
            force_images=True,
        )

    def test_forced_image_ingest_replaces_an_existing_cached_file(self):
        cache = _ImageCache(self.db)
        downloads = []
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                cache,
                directory,
                downloader=lambda url: downloads.append(url) or b"image-data",
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda target: "hash",
            )
            document = {
                "images": [
                    {
                        "type": "Primary",
                        "url": "https://images.example/poster.jpg",
                    }
                ]
            }
            image_ingest.ingest("tmdb", "movie", "10", "en", document)
            result = image_ingest.ingest(
                "tmdb", "movie", "10", "en", document, force=True
            )

        self.assertEqual(len(downloads), 2)
        self.assertEqual(result, {"ready": 1, "failed": 0, "skipped": 0})

    def test_image_download_enters_stream_response_context(self):
        requests = []

        def handler(request):
            requests.append(str(request.url))
            if request.url.path == "/poster.jpg":
                return httpx.Response(
                    302, headers={"location": "/redirected-poster.jpg"}
                )
            return httpx.Response(
                200,
                headers={"content-type": "image/jpeg"},
                content=b"image-data",
            )

        cache = _ImageCache(self.db)
        client = httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=False
        )
        try:
            with tempfile.TemporaryDirectory() as directory:
                image_ingest = MetadataImageIngestService(
                    cache,
                    directory,
                    encoder=lambda content, target, suffix: target.write_bytes(
                        bytes(content)
                    ),
                )
                target = Path(directory) / "poster.webp"
                with (
                    patch.object(image_ingest, "_validate_provider_url"),
                    patch.object(
                        MetadataImageIngestService._http_local,
                        "client",
                        client,
                        create=True,
                    ),
                ):
                    image_ingest._download("https://images.example/poster.jpg", target)

                self.assertEqual(target.read_bytes(), b"image-data")
        finally:
            client.close()

        self.assertEqual(
            requests,
            [
                "https://images.example/poster.jpg",
                "https://images.example/redirected-poster.jpg",
            ],
        )

    def test_public_redirect_hosts_are_accepted(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "app.metadata_services.socket.getaddrinfo",
                return_value=[(None, None, None, None, ("8.8.8.8", 443))],
            ),
        ):
            MetadataImageIngestService._validate_provider_url(
                "https://archive.org/download/mbid-id/front.jpg"
            )

    def test_ingest_document_materializes_aggregated_series(self):
        cache = _ImageCache(self.db)
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                cache,
                directory,
                downloader=lambda url: b"series-image",
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda target: "hash",
            )
            ingest = MetadataIngestService(
                _Fetcher(),
                _Settings(["en"]),
                image_ingest=image_ingest,
                background_assets=False,
            )
            ingest.ingest_document(
                "tvdb",
                "series",
                "series-1",
                "en",
                {
                    "images": [
                        {
                            "type": "Backdrop",
                            "url": "https://images.example/series.jpg",
                            "language": None,
                        }
                    ]
                },
            )

            self.assertEqual(len(cache.rows), 1)
            self.assertEqual(cache.rows[0][0:4], ("tvdb", "series", "series-1", None))

    def test_failed_webp_encoding_does_not_record_a_ready_image(self):
        cache = _ImageCache(self.db)
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                cache,
                directory,
                downloader=lambda url: b"image-data",
                encoder=lambda content, target, suffix: (_ for _ in ()).throw(
                    RuntimeError("encoder failed")
                ),
            )
            result = image_ingest.ingest(
                "tmdb",
                "movie",
                "10",
                "en",
                {
                    "images": [
                        {
                            "type": "Primary",
                            "url": "https://images.example/poster.jpg",
                            "language": "en",
                        }
                    ]
                },
            )

        self.assertEqual(result, {"ready": 0, "failed": 1, "skipped": 0})
        self.assertEqual(cache.rows, [])

    def test_ingest_persists_the_cached_artwork_blurhash(self):
        cache = _ImageCache(self.db)
        with tempfile.TemporaryDirectory() as directory:
            image_ingest = MetadataImageIngestService(
                cache,
                directory,
                downloader=lambda url: b"image-data",
                encoder=lambda content, target, suffix: target.write_bytes(b"webp"),
                hasher=lambda target: "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
            )
            image_ingest.ingest(
                "tmdb",
                "movie",
                "10",
                "en",
                {
                    "images": [
                        {"type": "Primary", "url": "https://images.example/poster.jpg"}
                    ]
                },
            )

        self.assertEqual(cache.rows[0][-2], "LEHV6nWB2yk8pyo0adR*.7kCMdnj")


if __name__ == "__main__":
    unittest.main()
