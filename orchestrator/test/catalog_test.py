import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.catalog import (
    Catalog,
    _CatalogDatabase,
    _CatalogReadContext,
    _sanitize_projected_lastfm,
)
from app.database import DatabaseHandler
from app.models.account import Account
from app.models.metadata import IMAGE_LANGUAGE_SCHEMA
from app.passwords import password_hasher
from fastapi import HTTPException


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        statements = [
            "CREATE TABLE users(id TEXT UNIQUE,username TEXT UNIQUE,password TEXT,password_scheme TEXT,disabled INTEGER DEFAULT 0)",
            "CREATE TABLE user_sessions(id TEXT PRIMARY KEY,user_id TEXT,token_hash TEXT UNIQUE,expires_at TEXT,created_at TEXT,last_seen_at TEXT)",
            "CREATE TABLE libraries(id TEXT PRIMARY KEY,name TEXT,type TEXT,scan_state TEXT,last_scan_finished_at TEXT,directory TEXT)",
            "CREATE TABLE user_library_access(user_id TEXT,library_id TEXT,created_at TEXT,PRIMARY KEY(user_id,library_id))",
            "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT,relative_path TEXT,season_number INTEGER,episode_number INTEGER,episode_end_number INTEGER,track_number INTEGER,created_at TEXT,updated_at TEXT)",
            "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,identifier_type TEXT,provider_id TEXT,is_primary INTEGER)",
            "CREATE TABLE metadata_cache(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,payload TEXT,fetched_at TEXT,expires_at TEXT)",
            "CREATE TABLE metadata_settings(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT)",
            "CREATE TABLE account_preferences(user_id TEXT PRIMARY KEY,watch_history_enabled INTEGER NOT NULL DEFAULT 1)",
            "CREATE TABLE user_item_state(user_id TEXT,entity_id TEXT,favorite INTEGER,played INTEGER,play_count INTEGER,position_seconds REAL,duration_seconds REAL,last_played_at TEXT,updated_at TEXT,PRIMARY KEY(user_id,entity_id))",
        ]
        for statement in statements:
            self.db.execute(statement)
        self.db.execute(
            "INSERT INTO libraries VALUES('allowed','Allowed','movies','ready',NULL,NULL)"
        )
        self.db.execute(
            "INSERT INTO libraries VALUES('hidden','Hidden','movies','ready',NULL,NULL)"
        )

    def tearDown(self):
        self.db.close()

    def test_catalog_database_routes_mutations_through_writer(self):
        with tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parents[2]
        ) as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                database.execute("CREATE TABLE values_table(value TEXT)")
                database.execute("INSERT INTO values_table VALUES('enumerating')")
                catalog_database = _CatalogDatabase(database)

                catalog_database.execute(
                    "UPDATE values_table SET value='ready' WHERE value='enumerating'"
                )
                self.assertEqual(
                    catalog_database.execute("SELECT value FROM values_table"),
                    [("ready",)],
                )
            finally:
                database.close()

    def account(self):
        value = Account.__new__(Account)
        value.db = self.db
        return value

    def catalog(self):
        value = Catalog.__new__(Catalog)
        value.db = self.db
        return value

    def seed_item(self):
        self.db.execute(
            "INSERT INTO library_entities VALUES('movie','allowed',NULL,'movie','Movie',NULL,NULL,NULL,NULL,'2026','2026')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES('movie','tmdb','movie','10',1)"
        )
        for locale, payload in {
            "en": {
                "title": "English",
                "overview": "English overview",
                "originalLanguage": "ja",
                "trailers": [{"url": "https://youtube.com/en", "language": "en"}],
                "images": [
                    {
                        "type": "Primary",
                        "url": "en.jpg",
                        "language": "en",
                        "provider": "tmdb",
                    }
                ],
            },
            "ja": {
                "title": "Japanese",
                "originalLanguage": "ja",
                "trailers": [{"url": "https://youtube.com/ja", "language": "ja"}],
                "images": [
                    {
                        "type": "Primary",
                        "url": "neutral.jpg",
                        "language": None,
                        "provider": "tmdb",
                    }
                ],
            },
        }.items():
            payload["_imageLanguageSchema"] = IMAGE_LANGUAGE_SCHEMA
            self.db.execute(
                "INSERT INTO metadata_cache VALUES('tmdb','movie','10',?,?,?,?)",
                (locale, json.dumps(payload), "now", "later"),
            )

    def test_similar_fallback_limits_candidate_hydration_and_serializes_only_results(
        self,
    ):
        """Bound fallback candidates and verify the production-shaped query plan."""
        self.db.execute(
            "CREATE INDEX idx_library_entities_home_recent "
            "ON library_entities(library_id,entity_type,parent_id,created_at DESC,id)"
        )
        for index in range(300):
            entity_id = f"candidate-{index:03}"
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    "allowed",
                    None,
                    "movie",
                    entity_id,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )

        query_plan = self.db.execute(
            "EXPLAIN QUERY PLAN SELECT id,library_id,parent_id,entity_type,"
            "relative_path,season_number,episode_number,episode_end_number,"
            "created_at,updated_at FROM library_entities WHERE id<>? "
            "AND library_id IN (SELECT value FROM json_each(?)) "
            "AND entity_type=? LIMIT ?",
            ("source", '["allowed"]', "movie", 128),
        )
        self.assertTrue(
            any(
                "SEARCH library_entities USING INDEX idx_library_entities_home_recent"
                in row[3]
                and "library_id=? AND entity_type=?" in row[3]
                for row in query_plan
            ),
            query_plan,
        )

        catalog = self.catalog()
        source_row = (
            "source",
            "allowed",
            None,
            "movie",
            "source",
            None,
            None,
            None,
            None,
            "2026",
            "2026",
        )
        metadata_calls = []

        def metadata(_user_id, entity_id, _language):
            """Record each candidate metadata lookup."""
            metadata_calls.append(entity_id)
            return {"metadata": {"genres": ["Drama"], "title": entity_id}}

        def serialize(_user_id, row, value, **_kwargs):
            """Return the small projection used by the fallback test."""
            return {"id": row[0], "title": value["title"]}

        with (
            patch.object(catalog, "require_entity", return_value=source_row),
            patch.object(catalog, "allowed_libraries", return_value={"allowed"}),
            patch.object(catalog, "_read_model_ready", return_value=False),
            patch.object(catalog, "metadata", side_effect=metadata),
            patch.object(
                catalog, "_serialize", side_effect=serialize
            ) as serialize_mock,
            patch.object(self.db, "execute", wraps=self.db.execute) as execute_mock,
        ):
            small_page = catalog.similar("user", "source", "en", limit=8)
            candidate_calls_for_small_page = len(metadata_calls) - 1
            small_page_serializations = serialize_mock.call_count
            metadata_calls.clear()
            serialize_mock.reset_mock()

            large_page = catalog.similar("user", "source", "en", limit=40)
            candidate_calls_for_large_page = len(metadata_calls) - 1

        candidate_queries = [
            call
            for call in execute_mock.call_args_list
            if "WHERE id<>?" in call.args[0]
        ]
        self.assertEqual([call.args[1][-1] for call in candidate_queries], [128, 256])
        self.assertTrue(all("LIMIT ?" in call.args[0] for call in candidate_queries))
        self.assertEqual(candidate_calls_for_small_page, 128)
        self.assertEqual(candidate_calls_for_large_page, 256)
        self.assertEqual(small_page_serializations, 8)
        self.assertEqual(len(small_page["items"]), 8)
        self.assertEqual(len(large_page["items"]), 40)

    def test_similar_uses_indexed_genres_and_filters_hidden_libraries(self):
        """Use the indexed Similar path when the genre read model is ready."""
        user_id = self.account().create("similar-indexed", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (user_id, "allowed", "now"),
        )
        for entity_id, library_id in (
            ("source", "allowed"),
            ("match-many-genres", "allowed"),
            ("match-one-genre", "allowed"),
            ("hidden-match", "hidden"),
        ):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    library_id,
                    None,
                    "movie",
                    entity_id,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,title_sort TEXT,PRIMARY KEY(entity_id,locale))"
        )
        self.db.execute(
            "CREATE TABLE catalog_item_genres(entity_id TEXT,locale TEXT,library_id TEXT,entity_type TEXT,genre_key TEXT,genre_name TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        for entity_id in (
            "source",
            "match-many-genres",
            "match-one-genre",
            "hidden-match",
        ):
            self.db.execute(
                "INSERT INTO catalog_item_projection VALUES(?,?,?)",
                (entity_id, "en", entity_id),
            )
        for entity_id, library_id, genre_key in (
            ("source", "allowed", "drama"),
            ("source", "allowed", "comedy"),
            ("match-many-genres", "allowed", "drama"),
            ("match-many-genres", "allowed", "comedy"),
            ("match-one-genre", "allowed", "drama"),
            ("hidden-match", "hidden", "drama"),
        ):
            self.db.execute(
                "INSERT INTO catalog_item_genres VALUES(?,?,?,?,?,?)",
                (entity_id, "en", library_id, "movie", genre_key, genre_key),
            )

        catalog = self.catalog()
        catalog.metadata = lambda *_args: {"metadata": {"genres": ["Drama"]}}
        catalog._hydrate_rows = lambda _user, rows, _language: [
            {"id": row[0]} for row in rows
        ]

        result = catalog.similar(user_id, "source", "en")

        self.assertEqual(
            [item["id"] for item in result["items"]],
            ["match-many-genres", "match-one-genre"],
        )

    def test_credits_supports_legacy_localization_value_column(self):
        """Deployed databases may use ``value`` instead of ``name``."""
        self.db.execute(
            "INSERT INTO library_entities VALUES('credit-movie','allowed',NULL,'movie','Credit',NULL,NULL,NULL,NULL,'2026','2026')"
        )
        account = self.account().create("credits-user", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.db.execute(
            "CREATE TABLE people(id TEXT PRIMARY KEY, local_path TEXT, image_blur_hash TEXT, updated_at TEXT)"
        )
        self.db.execute(
            "CREATE TABLE entity_person_credits(id TEXT PRIMARY KEY, entity_id TEXT, person_id TEXT, locale TEXT, credit_type TEXT, role TEXT, department TEXT, credit_order INTEGER)"
        )
        self.db.execute(
            "CREATE TABLE person_localizations(person_id TEXT, locale TEXT, value TEXT, updated_at TEXT)"
        )
        self.db.execute("INSERT INTO people VALUES('person-1',NULL,NULL,'now')")
        self.db.execute(
            "INSERT INTO entity_person_credits VALUES('credit-1','credit-movie','person-1','en','cast','Hero',NULL,0)"
        )
        self.db.execute(
            "INSERT INTO person_localizations VALUES('person-1','en','Legacy Actor','now')"
        )

        result = self.catalog().credits(account["id"], "credit-movie", "en")

        self.assertEqual(result["cast"][0]["name"], "Legacy Actor")

    def test_hydrated_episode_rows_include_the_parent_series_name(self):
        catalog = self.catalog()
        account_id = "user-1"
        episode_row = (
            "episode-1",
            "allowed",
            "season-1",
            "episode",
            "Episode.mkv",
            1,
            1,
            None,
            "2026",
            "2026",
        )
        with (
            patch.object(
                catalog,
                "_entity_row",
                return_value=(
                    "season-1",
                    "allowed",
                    "series-1",
                    "season",
                    "Season",
                    1,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            ),
            patch.object(
                catalog, "_series_metadata", return_value={"title": "Example Series"}
            ),
            patch.object(
                catalog, "metadata", return_value={"metadata": {"title": "Pilot"}}
            ),
        ):
            value = catalog._hydrate_rows(account_id, [episode_row], "en")[0]

        self.assertEqual("Example Series", value["seriesName"])
        self.assertEqual("series-1", value["seriesId"])

    def seed_series_hierarchy(self):
        account = self.account().create("series", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "series-1",
                "allowed",
                None,
                "series",
                "Example",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "season-1",
                "allowed",
                "series-1",
                "season",
                "Example/Season 1",
                1,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        for entity_id, episode, title in (
            ("episode-10", 10, "Episode 10"),
            ("episode-2", 2, "Episode 2"),
            ("episode-1", 1, "Episode 1"),
        ):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    "allowed",
                    "season-1",
                    "episode",
                    f"Example/Season 1/{title}",
                    1,
                    episode,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "episode-unset",
                "allowed",
                "season-1",
                "episode",
                "Example/Season 1/Unaired",
                1,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        for entity_id, season in (("season-10", 10), ("season-2", 2), ("season-3", 3)):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    "allowed",
                    "series-1",
                    "season",
                    f"Example/Season {season}",
                    season,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
        return account["id"]

    def add_series_episodes(
        self, user_id, series_id, episode_numbers, library_id="allowed", grant=True
    ):
        """Create a series, season, and episodes in the test catalog."""
        season_id = f"{series_id}-season"
        if grant:
            self.db.execute(
                "INSERT OR IGNORE INTO user_library_access VALUES(?,?,?)",
                (user_id, library_id, "now"),
            )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                series_id,
                library_id,
                None,
                "series",
                series_id,
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                season_id,
                library_id,
                series_id,
                "season",
                f"{series_id}/Season 1",
                1,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        episode_ids = []
        for number in episode_numbers:
            episode_id = f"{series_id}-episode-{number}"
            episode_ids.append(episode_id)
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    episode_id,
                    library_id,
                    season_id,
                    "episode",
                    f"{series_id}/Season 1/Episode {number}",
                    1,
                    number,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
        return episode_ids

    def add_play_state(self, user_id, entity_id, activity_at, position=0, played=1):
        """Insert a synthetic user item state for a test."""
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (
                user_id,
                entity_id,
                0,
                played,
                int(bool(played)),
                position,
                100,
                activity_at,
                activity_at,
            ),
        )

    @staticmethod
    def patch_catalog_metadata(catalog):
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {"title": entity_id.replace("-", " ")}
        }

    def create_date_projection_tables(self):
        self.db.execute(
            "CREATE TABLE catalog_entity_rollups("
            "entity_id TEXT PRIMARY KEY,library_id TEXT,added_ns INTEGER,last_added_ns INTEGER)"
        )
        self.db.execute(
            "CREATE TABLE catalog_projection_status("
            "library_id TEXT PRIMARY KEY,state TEXT)"
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_hierarchy_defaults_to_numeric_episode_order_and_paginates(
        self, _languages
    ):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)

        first_page = catalog.list_items(
            user_id, "allowed", "en", parent_id="season-1", page_size=2
        )
        second_page = catalog.list_items(
            user_id, "allowed", "en", parent_id="season-1", page=2, page_size=2
        )

        self.assertEqual(
            [item["id"] for item in first_page["items"] + second_page["items"]],
            ["episode-1", "episode-2", "episode-10", "episode-unset"],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_hierarchy_pagination_avoids_metadata_for_unselected_rows(self, _languages):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        calls = []

        def metadata(_user_id, entity_id, _language):
            calls.append(entity_id)
            return {"metadata": {"title": entity_id}}

        catalog.metadata = metadata

        result = catalog.list_items(
            user_id, "allowed", "en", parent_id="season-1", page_size=2
        )

        self.assertEqual(
            [item["id"] for item in result["items"]], ["episode-1", "episode-2"]
        )
        self.assertNotIn("episode-10", calls)
        self.assertNotIn("episode-unset", calls)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_episode_serialization_includes_the_resolved_series_poster(
        self, _languages
    ):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {
                "title": entity_id,
                "images": (
                    {
                        "Primary": {
                            "url": "/api/catalog/items/series-1/images/Primary?language=en"
                        }
                    }
                    if entity_id == "series-1"
                    else {}
                ),
                "date": "2026-04-01" if entity_id == "series-1" else None,
            }
        }

        result = catalog.list_items(user_id, "allowed", "en", parent_id="season-1")

        self.assertEqual(
            "/api/catalog/items/series-1/images/Primary?language=en",
            result["items"][0]["seriesPrimaryImage"]["url"],
        )
        self.assertEqual(2026, result["items"][0]["seriesProductionYear"])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_hierarchy_defaults_to_numeric_season_order(self, _languages):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)

        result = catalog.list_items(user_id, "allowed", "en", parent_id="series-1")

        self.assertEqual(
            [item["id"] for item in result["items"]],
            ["season-1", "season-2", "season-3", "season-10"],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_explicit_title_sort_overrides_hierarchy_order(self, _languages):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {
                "title": {
                    "series-1": "Series",
                    "episode-1": "Zulu",
                    "episode-2": "Alpha",
                    "episode-10": "Middle",
                    "episode-unset": "Omega",
                }[entity_id]
            }
        }

        result = catalog.list_items(
            user_id, "allowed", "en", parent_id="season-1", sort_by="title"
        )

        self.assertEqual(
            [item["id"] for item in result["items"]],
            ["episode-2", "episode-10", "episode-unset", "episode-1"],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_added_and_last_added_aggregate_playable_file_mtimes(self, _languages):
        user_id = self.seed_series_hierarchy()
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "series-2",
                "allowed",
                None,
                "series",
                "Other",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "episode-20",
                "allowed",
                "series-2",
                "episode",
                "Other/Episode",
                1,
                1,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,?,?)",
            (
                "file-1",
                "episode-1",
                "episode-1.mkv",
                "media",
                1_700_000_000_000_000_000,
            ),
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,?,?)",
            (
                "file-2",
                "episode-2",
                "episode-2.mkv",
                "media",
                1_800_000_000_000_000_000,
            ),
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,?,?)",
            (
                "file-3",
                "episode-20",
                "episode-20.mkv",
                "media",
                1_750_000_000_000_000_000,
            ),
        )
        catalog = self.catalog()
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {"title": entity_id}
        }

        added = catalog.list_items(
            user_id, "allowed", "en", sort_by="added", sort_order="ascending"
        )
        latest = catalog.list_items(
            user_id, "allowed", "en", sort_by="lastAdded", sort_order="descending"
        )

        self.assertEqual(
            [item["id"] for item in added["items"]], ["series-1", "series-2"]
        )
        self.assertEqual(
            [item["id"] for item in latest["items"]], ["series-1", "series-2"]
        )
        self.assertEqual(added["items"][0]["addedAt"], "2023-11-14T22:13:20+00:00")
        self.assertEqual(added["items"][0]["lastAddedAt"], "2027-01-15T08:00:00+00:00")

    def test_collection_date_values_follow_authorized_members(self):
        user_id = self.account().create("collection-dates", "password-123")["id"]
        self.db.execute(
            "INSERT INTO libraries VALUES('collections','Collections','collection','ready',NULL,NULL)"
        )
        for library_id in ("allowed", "collections"):
            self.db.execute(
                "INSERT INTO user_library_access VALUES(?,?,?)",
                (user_id, library_id, "now"),
            )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "source-movie",
                "allowed",
                None,
                "movie",
                "Source",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "collection-1",
                "collections",
                None,
                "collection",
                "Collection",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "CREATE TABLE collection_members(collection_entity_id TEXT,source_entity_id TEXT,position INTEGER)"
        )
        self.db.execute(
            "INSERT INTO collection_members VALUES(?,?,?)",
            ("collection-1", "source-movie", 0),
        )
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,?,?)",
            (
                "source-file",
                "source-movie",
                "source.mkv",
                "media",
                1_800_000_000_000_000_000,
            ),
        )

        values = self.catalog()._date_values("collections", {"allowed", "collections"})

        self.assertEqual(
            values["collection-1"]["lastAddedAt"], "2027-01-15T08:00:00+00:00"
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_library_capability_probe_uses_parent_index(self, _languages):
        user_id = self.seed_series_hierarchy()
        self.db.execute(
            "CREATE INDEX idx_library_entities_parent_id "
            "ON library_entities(parent_id) WHERE parent_id IS NOT NULL"
        )
        plan = self.db.execute(
            "EXPLAIN QUERY PLAN SELECT DISTINCT parent.library_id "
            "FROM library_entities parent "
            "JOIN library_entities child ON child.parent_id=parent.id "
            "WHERE parent.library_id IN (?)",
            ("allowed",),
        )
        plan_text = " ".join(row[3] for row in plan)
        self.assertIn("SEARCH child", plan_text)
        self.assertNotIn("SCAN child", plan_text)
        libraries = self.catalog().libraries(user_id)
        self.assertTrue(libraries[0]["supportsLastAdded"])

    def test_libraries_sort_by_highest_order_first(self):
        self.db.execute(
            "ALTER TABLE libraries ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0"
        )
        self.db.execute(
            "INSERT INTO user_library_access VALUES('user','allowed','now'),('user','hidden','now')"
        )
        self.db.execute("UPDATE libraries SET sort_order=7 WHERE id='allowed'")
        self.db.execute("UPDATE libraries SET sort_order=-2 WHERE id='hidden'")

        values = self.catalog().libraries("user")

        self.assertEqual([value["id"] for value in values], ["allowed", "hidden"])
        self.assertEqual([value["sortOrder"] for value in values], [7, -2])

    def test_date_values_cache_overlapping_roots(self):
        self.seed_series_hierarchy()
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,?,?)",
            (
                "file-1",
                "episode-1",
                "episode-1.mkv",
                "media",
                1_800_000_000_000_000_000,
            ),
        )
        catalog = self.catalog()
        token = catalog._read_context.set(_CatalogReadContext(catalog, "series"))
        execute = self.db.execute
        date_queries = []

        def counted_execute(query, params=None):
            if "FROM media_files WHERE role='media'" in query:
                date_queries.append(query)
            return execute(query, params)

        try:
            self.db.execute = counted_execute
            first = catalog._date_values(
                "allowed", {"allowed"}, {"episode-1", "episode-2"}
            )
            second = catalog._date_values("allowed", {"allowed"}, {"episode-1"})
        finally:
            self.db.execute = execute
            catalog._read_context.reset(token)

        self.assertEqual(first["episode-1"], second["episode-1"])
        self.assertEqual(len(date_queries), 1)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_next_up_returns_without_episode_scan_when_user_has_no_state(
        self, _languages
    ):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        queries = []
        execute = self.db.execute

        def counted_execute(query, params=None):
            queries.append(query)
            return execute(query, params)

        self.db.execute = counted_execute
        try:
            result = catalog.home_next_up(user_id, "en")
        finally:
            self.db.execute = execute

        self.assertEqual(result, [])
        self.assertFalse(any("ROW_NUMBER" in query for query in queries))

    def test_partial_rollups_compute_only_missing_requested_roots(self):
        self.seed_series_hierarchy()
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "series-2",
                "allowed",
                None,
                "series",
                "Other",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "episode-20",
                "allowed",
                "series-2",
                "episode",
                "Other/Episode",
                1,
                1,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,?,?)",
            (
                "file-20",
                "episode-20",
                "episode-20.mkv",
                "media",
                1_900_000_000_000_000_000,
            ),
        )
        self.create_date_projection_tables()
        self.db.execute(
            "INSERT INTO catalog_projection_status VALUES(?,?)", ("allowed", "ready")
        )
        self.db.execute(
            "INSERT INTO catalog_entity_rollups VALUES(?,?,?,?)",
            (
                "series-1",
                "allowed",
                1_700_000_000_000_000_000,
                1_800_000_000_000_000_000,
            ),
        )

        values = self.catalog()._date_values(
            "allowed", {"allowed"}, {"series-1", "series-2"}
        )

        self.assertEqual(values["series-1"]["addedAt"], "2023-11-14T22:13:20+00:00")
        self.assertEqual(values["series-1"]["lastAddedAt"], "2027-01-15T08:00:00+00:00")
        self.assertEqual(values["series-2"]["addedAt"], "2030-03-17T17:46:40+00:00")
        self.assertEqual(values["series-2"]["lastAddedAt"], "2030-03-17T17:46:40+00:00")

    def test_scanning_library_ignores_stale_rollups(self):
        self.seed_series_hierarchy()
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        for file_id, entity_id, modified_ns in (
            ("file-1", "episode-1", 2_000_000_000_000_000_000),
            ("file-2", "episode-2", 2_100_000_000_000_000_000),
        ):
            self.db.execute(
                "INSERT INTO media_files VALUES(?,?,?,?,?)",
                (file_id, entity_id, f"{entity_id}.mkv", "media", modified_ns),
            )
        self.create_date_projection_tables()
        self.db.execute("UPDATE libraries SET scan_state='scanning' WHERE id='allowed'")
        self.db.execute(
            "INSERT INTO catalog_projection_status VALUES(?,?)", ("allowed", "ready")
        )
        self.db.execute(
            "INSERT INTO catalog_entity_rollups VALUES(?,?,?,?)",
            (
                "series-1",
                "allowed",
                1_000_000_000_000_000_000,
                1_100_000_000_000_000_000,
            ),
        )

        values = self.catalog()._date_values("allowed", {"allowed"}, {"series-1"})

        self.assertEqual(values["series-1"]["addedAt"], "2033-05-18T03:33:20+00:00")
        self.assertEqual(values["series-1"]["lastAddedAt"], "2036-07-18T13:20:00+00:00")

    def test_date_fallback_is_root_scoped_and_indexed(self):
        self.seed_series_hierarchy()
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "series-2",
                "allowed",
                None,
                "series",
                "Other",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "episode-20",
                "allowed",
                "series-2",
                "episode",
                "Other/Episode",
                1,
                1,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,?,?)",
            (
                "file-1",
                "episode-1",
                "episode-1.mkv",
                "media",
                1_800_000_000_000_000_000,
            ),
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,?,?)",
            (
                "file-20",
                "episode-20",
                "episode-20.mkv",
                "media",
                1_900_000_000_000_000_000,
            ),
        )
        catalog = self.catalog()
        execute = self.db.execute
        recursive_queries = []

        def counted_execute(query, params=None):
            if "WITH RECURSIVE entity_tree" in query:
                recursive_queries.append((query, params))
            return execute(query, params)

        self.db.execute = counted_execute
        try:
            values = catalog._date_values("allowed", {"allowed"}, {"series-1"})
        finally:
            self.db.execute = execute

        self.assertEqual(set(values), {"series-1"})
        self.assertEqual(len(recursive_queries), 1)
        self.assertNotIn("edges(parent_id", recursive_queries[0][0])
        self.assertIn(
            "child.parent_id = entity_tree.entity_id", recursive_queries[0][0]
        )

    def test_date_recursive_plan_probes_children_by_parent_index(self):
        self.seed_series_hierarchy()
        self.db.execute(
            "CREATE INDEX idx_library_entities_parent_id "
            "ON library_entities(parent_id) WHERE parent_id IS NOT NULL"
        )
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        plan = self.db.execute(
            """
            EXPLAIN QUERY PLAN
            WITH RECURSIVE entity_tree(root_id, entity_id) AS (
                SELECT id, id FROM library_entities
                WHERE library_id IN (?) AND id IN (?)
                UNION
                SELECT entity_tree.root_id, child.id
                FROM entity_tree
                CROSS JOIN library_entities child
                WHERE child.parent_id = entity_tree.entity_id
                  AND child.library_id IN (?)
            )
            SELECT entity_tree.root_id, MIN(media_files.modified_ns)
            FROM entity_tree
            LEFT JOIN media_files
              ON media_files.entity_id = entity_tree.entity_id
             AND media_files.role = 'media'
            GROUP BY entity_tree.root_id
            """,
            ("allowed", "series-1", "allowed"),
        )
        plan_text = " ".join(row[3] for row in plan)
        self.assertIn("SEARCH child", plan_text)
        self.assertNotIn("SCAN child", plan_text)

    def test_newest_media_plan_uses_timestamp_index(self):
        self.seed_series_hierarchy()
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        self.db.execute(
            "CREATE INDEX idx_media_files_role_modified_entity "
            "ON media_files(role, modified_ns DESC, entity_id, id)"
        )
        plan = self.db.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT f.entity_id, f.modified_ns, f.id
            FROM media_files f
            JOIN library_entities e ON e.id=f.entity_id
            WHERE f.role='media' AND e.library_id=? AND e.entity_type=?
            ORDER BY f.modified_ns DESC, f.entity_id, f.id
            LIMIT 256
            """,
            ("allowed", "episode"),
        )
        plan_text = " ".join(row[3] for row in plan)
        self.assertIn(
            "USING COVERING INDEX idx_media_files_role_modified_entity", plan_text
        )
        self.assertNotIn("USE TEMP B-TREE FOR ORDER BY", plan_text)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_continue_watching_plan_streams_from_partial_state_index(self, _languages):
        user_id = self.account().create("continue-plan", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (user_id, "allowed", "now"),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES('continue-movie','allowed',NULL,'movie','Continue.mkv',NULL,NULL,NULL,NULL,'2026','2026')"
        )
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, "continue-movie", 0, 0, 0, 20, 100, None, "2026"),
        )
        self.db.execute(
            "CREATE INDEX idx_user_item_state_continue "
            "ON user_item_state(user_id,COALESCE(last_played_at,updated_at) DESC,entity_id) "
            "WHERE played=0 AND duration_seconds>0 AND position_seconds>0"
        )
        catalog = self.catalog()
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {"title": entity_id}
        }
        selected_query = None
        selected_params = None
        execute = self.db.execute

        def capture_query(query, params=None):
            nonlocal selected_query, selected_params
            if "ORDER BY COALESCE(last_played_at,updated_at)" in query:
                selected_query = query
                selected_params = params
            return execute(query, params)

        self.db.execute = capture_query
        try:
            response = catalog.home_continue_watching(user_id, "en")
        finally:
            self.db.execute = execute

        self.assertEqual([item["id"] for item in response], ["continue-movie"])
        self.assertIsNotNone(selected_query)
        plan = execute("EXPLAIN QUERY PLAN " + selected_query, selected_params)
        plan_text = " ".join(str(row[3]) for row in plan)
        self.assertIn("idx_user_item_state_continue", plan_text)
        self.assertNotIn("TEMP B-TREE", plan_text)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_large_list_preloads_state_without_catalog_graph(self, _languages):
        user_id = self.account().create("large", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)", (user_id, "allowed", "now")
        )
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        for series_index in range(157):
            series_id = f"series-{series_index}"
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    series_id,
                    "allowed",
                    None,
                    "series",
                    series_id,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
            for episode_index in range(26 if series_index < 82 else 25):
                episode_id = f"{series_id}-episode-{episode_index}"
                self.db.execute(
                    "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        episode_id,
                        "allowed",
                        series_id,
                        "episode",
                        episode_id,
                        1,
                        episode_index + 1,
                        None,
                        None,
                        "2026",
                        "2026",
                    ),
                )
                if episode_index == 0:
                    self.db.execute(
                        "INSERT INTO media_files VALUES(?,?,?,?,?)",
                        (
                            f"{episode_id}-file",
                            episode_id,
                            f"{episode_id}.mkv",
                            "media",
                            1_700_000_000_000_000_000 + series_index,
                        ),
                    )
                    self.db.execute(
                        "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
                        (user_id, episode_id, 0, 1, 1, 0, 0, None, "2026"),
                    )
        catalog = self.catalog()
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {"title": entity_id}
        }
        graph_calls = 0
        state_queries = 0
        graph = catalog._relationship_graph_uncached
        execute = self.db.execute

        def counted_graph(value):
            nonlocal graph_calls
            graph_calls += 1
            return graph(value)

        def counted_execute(query, params=None):
            nonlocal state_queries
            if query.startswith("SELECT s.entity_id,s.favorite"):
                state_queries += 1
            return execute(query, params)

        catalog._relationship_graph_uncached = counted_graph
        self.db.execute = counted_execute
        try:
            started = time.monotonic()
            result = catalog.list_items(user_id, "allowed", "en", page_size=40)
            elapsed = time.monotonic() - started
        finally:
            self.db.execute = execute

        self.assertEqual(len(result["items"]), 40)
        self.assertEqual(graph_calls, 0)
        self.assertLessEqual(state_queries, 3)
        self.assertLess(elapsed, 2.0)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_newly_added_uses_playable_file_times_and_leaf_items(self, _languages):
        user_id = self.seed_series_hierarchy()
        self.db.execute("UPDATE libraries SET type='tv_series' WHERE id='allowed'")
        self.db.execute(
            "INSERT INTO libraries VALUES('movies','Movies','movies','ready',NULL,NULL)"
        )
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)", (user_id, "movies", "now")
        )
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "movie-new",
                "movies",
                None,
                "movie",
                "New",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "movie-old",
                "movies",
                None,
                "movie",
                "Old",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "hidden-movie",
                "hidden",
                None,
                "movie",
                "Hidden",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        for row in (
            (
                "episode-1-file",
                "episode-1",
                "episode-1.mkv",
                "media",
                1_700_000_000_000_000_000,
            ),
            (
                "episode-2-file",
                "episode-2",
                "episode-2.mkv",
                "media",
                1_800_000_000_000_000_000,
            ),
            (
                "movie-new-file",
                "movie-new",
                "new.mkv",
                "media",
                1_750_000_000_000_000_000,
            ),
            (
                "movie-old-file",
                "movie-old",
                "old.mkv",
                "media",
                1_600_000_000_000_000_000,
            ),
            (
                "hidden-file",
                "hidden-movie",
                "hidden.mkv",
                "media",
                1_900_000_000_000_000_000,
            ),
        ):
            self.db.execute("INSERT INTO media_files VALUES(?,?,?,?,?)", row)
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)

        home = catalog.home(user_id, "en")
        self.assertTrue(
            all(row["titleKey"] == "newlyAddedOn" for row in home["libraryRows"])
        )
        rows = {
            row["libraryId"]: row
            for row in home["libraryRows"]
            if row["titleKey"] == "newlyAddedOn"
        }

        self.assertEqual(
            [item["id"] for item in rows["allowed"]["items"]],
            ["episode-2"],
        )
        self.assertTrue(rows["allowed"]["stackEpisodes"])
        self.assertEqual(rows["allowed"]["items"][0]["seriesName"], "series 1")
        self.assertEqual(
            [item["id"] for item in rows["movies"]["items"]], ["movie-new", "movie-old"]
        )
        self.assertFalse(rows["movies"]["stackEpisodes"])
        self.assertNotIn("hidden", rows)

        allowed_row = catalog.home_library(user_id, "en", "allowed")
        self.assertEqual([item["id"] for item in allowed_row["items"]], ["episode-2"])
        self.assertTrue(allowed_row["stackEpisodes"])
        self.assertIsNone(catalog.home_library(user_id, "en", "hidden"))

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_newly_added_fills_series_cards_and_keeps_each_latest_batch(
        self, _languages
    ):
        user_id = self.account().create("series-diversity", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (user_id, "allowed", "now"),
        )
        self.db.execute("UPDATE libraries SET type='tv_series' WHERE id='allowed'")
        self.db.execute(
            "CREATE TABLE media_files("
            "id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,"
            "role TEXT,modified_ns INTEGER)"
        )

        base_ns = 1_800_000_000_000_000_000
        batch_window_ns = 3_600_000_000_000
        added_episodes: dict[str, int] = {}
        for series_index in range(18):
            series_id = f"series-{series_index:02}"
            episode_numbers = range(19) if series_index == 0 else (1,)
            episode_ids = self.add_series_episodes(
                user_id, series_id, episode_numbers, grant=False
            )
            for number, episode_id in zip(episode_numbers, episode_ids):
                if series_index == 0 and number == 0:
                    modified_ns = base_ns - 2 * batch_window_ns
                elif series_index == 0:
                    modified_ns = base_ns - (number - 1) * 60_000_000_000
                else:
                    modified_ns = base_ns - (2 * series_index) * batch_window_ns
                added_episodes[episode_id] = modified_ns
                self.db.execute(
                    "INSERT INTO media_files VALUES(?,?,?,?,?)",
                    (
                        f"{episode_id}-file",
                        episode_id,
                        f"{episode_id}.mkv",
                        "media",
                        modified_ns,
                    ),
                )

        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)
        row = catalog.home_library(user_id, "en", "allowed")

        self.assertTrue(row["stackEpisodes"])
        self.assertEqual(len({item["seriesId"] for item in row["items"]}), 18)
        self.assertEqual(
            [item["seriesId"] for item in row["items"][:18]], ["series-00"] * 18
        )
        self.assertEqual(len(row["items"]), 35)
        self.assertNotIn("series-00-episode-0", {item["id"] for item in row["items"]})
        self.assertEqual(
            list(dict.fromkeys(item["seriesId"] for item in row["items"])),
            [f"series-{index:02}" for index in range(18)],
        )

        self.db.execute(
            "CREATE TABLE catalog_entity_summary("
            "entity_id TEXT,library_id TEXT,entity_type TEXT,media_file_count INTEGER,"
            "last_added_sort_ns INTEGER,media_last_added_ns INTEGER)"
        )
        for episode_id, modified_ns in added_episodes.items():
            self.db.execute(
                "INSERT INTO catalog_entity_summary VALUES(?,?,?,?,?,?)",
                (
                    episode_id,
                    "allowed",
                    "episode",
                    1,
                    modified_ns,
                    modified_ns,
                ),
            )
        read_model_catalog = self.catalog()
        read_model_catalog._read_model_ready = lambda: True
        self.assertEqual(
            [row[0] for row in read_model_catalog._newly_added_episode_rows("allowed")],
            [row[0] for row in catalog._newly_added_episode_rows("allowed")],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_featured_uses_series_added_date(self, _languages):
        from api.zenstream import client_routes
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        user_id = self.account().create("featured-order", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (user_id, "allowed", "now"),
        )
        for row in (
            (
                "series",
                "allowed",
                None,
                "series",
                "Series",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
            (
                "season",
                "allowed",
                "series",
                "season",
                "Series/Season 1",
                1,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
            (
                "episode-1",
                "allowed",
                "season",
                "episode",
                "Series/Season 1/Episode 1",
                1,
                1,
                None,
                None,
                "2026",
                "2026",
            ),
            (
                "episode-2",
                "allowed",
                "season",
                "episode",
                "Series/Season 1/Episode 2",
                1,
                2,
                None,
                None,
                "2026",
                "2026",
            ),
            (
                "movie",
                "allowed",
                None,
                "movie",
                "Movie",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
            (
                "collection",
                "allowed",
                None,
                "collection",
                "Collection",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        ):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)", row
            )
        self.db.execute(
            "CREATE TABLE catalog_entity_summary(entity_id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT,playable_leaf_count INTEGER,media_file_count INTEGER,media_added_ns INTEGER,media_last_added_ns INTEGER,added_sort_ns INTEGER,last_added_sort_ns INTEGER,generation INTEGER,updated_at TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT,PRIMARY KEY(entity_id,locale))"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        for entity_id, entity_type, added_ns, last_added_ns in (
            ("series", "series", 100, 300),
            ("movie", "movie", 250, 250),
            ("collection", "collection", 275, 275),
        ):
            self.db.execute(
                "INSERT INTO catalog_entity_summary VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    "allowed",
                    None,
                    entity_type,
                    1,
                    1,
                    added_ns,
                    last_added_ns,
                    added_ns,
                    last_added_ns,
                    1,
                    "2026",
                ),
            )
            self.db.execute(
                "INSERT INTO catalog_item_projection VALUES(?,?,?)",
                (entity_id, "en", json.dumps({"title": entity_id})),
            )
        self.db.execute(
            "INSERT INTO library_entities VALUES('hidden-newest','hidden',NULL,'movie','Hidden',NULL,NULL,NULL,NULL,'9999','9999')"
        )
        self.db.execute(
            "INSERT INTO catalog_entity_summary VALUES('hidden-newest','hidden',NULL,'movie',1,1,400,400,400,400,1,'2026')"
        )
        catalog = self.catalog()
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {
                "title": "Straße 音楽" if entity_id == "movie" else entity_id,
                "overview": "Long synopsis",
            }
        }

        featured = catalog.home_featured(user_id, "en")
        aggregate = catalog.home(user_id, "en")

        self.assertEqual([item["id"] for item in featured], ["movie", "series"])
        self.assertEqual(
            [item["id"] for item in aggregate["latestItems"][:2]],
            ["movie", "series"],
        )

        app = FastAPI()
        app.include_router(client_routes.router)
        with (
            patch.object(client_routes, "catalog", catalog),
            patch.object(
                client_routes, "_require_account", return_value=({"id": user_id}, "")
            ),
            TestClient(app) as client,
        ):
            path = "/api/catalog/home?section=featured&language=en"
            for state in ("ready", "building"):
                with self.subTest(state=state):
                    self.db.execute(
                        "UPDATE catalog_read_model_status SET state=? WHERE id=1",
                        (state,),
                    )
                    with patch.object(
                        catalog, "_hydrate_rows", wraps=catalog._hydrate_rows
                    ) as hydrate:
                        response = client.get(path + "&view=card&limit=1")
                    self.assertEqual(response.status_code, 200)
                    result = response.json()
                    self.assertEqual(
                        [item["id"] for item in result["latestItems"]], ["movie"]
                    )
                    self.assertEqual(
                        result["latestItems"][0]["metadata"], {"title": "Straße 音楽"}
                    )
                    self.assertEqual(
                        [row[0] for row in hydrate.call_args.args[1]], ["movie"]
                    )
                    complete = client.get(path + "&view=full").json()["latestItems"]
                    self.assertEqual(
                        [item["id"] for item in complete], ["movie", "series"]
                    )
                    self.assertEqual(
                        complete[0]["metadata"]["overview"], "Long synopsis"
                    )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_recommendations_use_recent_local_genres_and_library_grants(
        self, _languages
    ):
        user_id = self.account().create("home-recommendations", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (user_id, "allowed", "now"),
        )
        self.seed_item()
        for entity_id, library_id in (
            ("drama-one", "allowed"),
            ("drama-two", "allowed"),
            ("hidden-drama", "hidden"),
        ):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    library_id,
                    None,
                    "movie",
                    entity_id,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, "movie", 0, 1, 1, 0, 100, "2026-05-01", "2026-05-01"),
        )
        self.db.execute(
            "CREATE TABLE catalog_entity_summary(entity_id TEXT PRIMARY KEY)"
        )
        self.db.execute(
            "CREATE TABLE catalog_item_projection("
            "entity_id TEXT,locale TEXT,rating_sort REAL,title_sort TEXT,payload TEXT,"
            "PRIMARY KEY(entity_id,locale))"
        )
        self.db.execute(
            "CREATE TABLE catalog_item_genres("
            "entity_id TEXT,locale TEXT,library_id TEXT,entity_type TEXT,"
            "genre_key TEXT,genre_name TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        for entity_id, library_id, title, rating in (
            ("movie", "allowed", "Watched", 0),
            ("drama-one", "allowed", "Drama One", 8.0),
            ("drama-two", "allowed", "Drama Two", 7.0),
            ("hidden-drama", "hidden", "Hidden", 10.0),
        ):
            self.db.execute(
                "INSERT INTO catalog_item_projection VALUES(?,?,?,?,?)",
                (entity_id, "en", rating, title.casefold(), "{}"),
            )
            self.db.execute(
                "INSERT INTO catalog_item_genres VALUES(?,?,?,?,?,?)",
                (entity_id, "en", library_id, "movie", "drama", "Drama"),
            )
        catalog = self.catalog()
        catalog._hydrate_rows = lambda _user, rows, _language: [
            {"id": row[0]} for row in rows
        ]

        result = catalog.home_recommendations(user_id, "en")

        self.assertEqual([item["id"] for item in result], ["drama-one", "drama-two"])
        self.assertNotIn("hidden-drama", {item["id"] for item in result})
        self.assertNotIn("movie", {item["id"] for item in result})

    def test_home_recommendations_do_not_use_history_when_disabled(self):
        user_id = self.account().create("home-recommendations-off", "password-123")[
            "id"
        ]
        self.db.execute(
            "INSERT INTO account_preferences(user_id,watch_history_enabled) VALUES(?,0)",
            (user_id,),
        )

        self.assertEqual(self.catalog().home_recommendations(user_id, "en"), [])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_newly_added_serializes_only_selected_items(self, _languages):
        user_id = self.account().create("home-limit", "password-123")["id"]
        self.db.execute("UPDATE libraries SET type='movies' WHERE id='allowed'")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)", (user_id, "allowed", "now")
        )
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )
        for index in range(40):
            entity_id = f"movie-{index}"
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    "allowed",
                    None,
                    "movie",
                    entity_id,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
            self.db.execute(
                "INSERT INTO media_files VALUES(?,?,?,?,?)",
                (
                    f"file-{index}",
                    entity_id,
                    f"{entity_id}.mkv",
                    "media",
                    1_700_000_000_000_000_000 + index,
                ),
            )
        catalog = self.catalog()
        metadata_calls = 0

        def metadata(_user_id, entity_id, _language):
            nonlocal metadata_calls
            metadata_calls += 1
            return {"metadata": {"title": entity_id}}

        catalog.metadata = metadata
        catalog._home_discovery_items = lambda *_args: []
        catalog._home_top_rated_row = lambda *_args: None

        result = catalog.home(user_id, "en")

        self.assertEqual(len(result["libraryRows"][0]["items"]), 18)
        self.assertEqual(metadata_calls, 18)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_top_rated_rows_are_scoped_sorted_and_exclude_unrated(
        self, _languages
    ):
        user_id = self.account().create("top-rated", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)", (user_id, "allowed", "now")
        )
        for entity_id in ("movie-z", "movie-a", "movie-unrated"):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    "allowed",
                    None,
                    "movie",
                    entity_id,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
        catalog = self.catalog()
        ratings = {
            "movie-z": (9.0, "Zulu"),
            "movie-a": (9.0, "Alpha"),
            "movie-unrated": (0, "Unrated"),
        }
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {
                "title": ratings[entity_id][1],
                "communityRating": ratings[entity_id][0],
            }
        }

        row = catalog._home_top_rated_row(
            user_id,
            "en",
            {"id": "allowed", "name": "Allowed", "type": "movies"},
        )

        self.assertIsNotNone(row)
        self.assertEqual(row["titleKey"], "topRated")
        self.assertEqual([item["id"] for item in row["items"]], ["movie-a", "movie-z"])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_derived_rows_use_existing_catalog_and_user_state(self, _languages):
        user_id = self.account().create("derived", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)", (user_id, "allowed", "now")
        )
        for entity_id, path, created_at in (
            ("movie-drama", "Drama", "2026-01-01"),
            ("movie-action", "Action", "2026-02-01"),
            ("movie-drama-2", "Drama 2", "2026-03-01"),
            ("hidden-movie", "Hidden", "2026-04-01"),
        ):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    "hidden" if entity_id == "hidden-movie" else "allowed",
                    None,
                    "movie",
                    path,
                    None,
                    None,
                    None,
                    None,
                    created_at,
                    created_at,
                ),
            )
        for entity_id, favorite, position, duration, last_played_at in (
            ("movie-action", 1, 0, 0, None),
            ("movie-drama", 0, 95, 100, "2026-04-02"),
            ("movie-drama-2", 0, 50, 100, "2026-04-03"),
            ("hidden-movie", 1, 100, 100, "2026-04-04"),
        ):
            self.db.execute(
                "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    user_id,
                    entity_id,
                    favorite,
                    int(position >= duration > 0),
                    0,
                    position,
                    duration,
                    last_played_at,
                    "2026-04-04",
                ),
            )
        catalog = self.catalog()
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {
                "title": entity_id.replace("movie-", "").title(),
                "tags": {
                    "movie-drama": ["Drama", "drama"],
                    "movie-action": ["Action"],
                    "movie-drama-2": ["Drama", "Action"],
                    "hidden-movie": ["Hidden"],
                }[entity_id],
            }
        }

        derived = catalog.home_derived(user_id, "en")

        self.assertEqual([item["id"] for item in derived["myList"]], ["movie-action"])
        self.assertEqual(
            [item["id"] for item in derived["recentlyPlayed"]], ["movie-drama"]
        )
        self.assertEqual(
            [row["genre"] for row in derived["genreRows"]], ["Action", "Drama"]
        )
        self.assertEqual(
            [item["id"] for item in derived["genreRows"][0]["items"]],
            ["movie-drama-2", "movie-action"],
        )
        self.assertNotIn("hidden-movie", str(derived))

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_groups_permission_filtered_favorite_music_and_orders_library_rows(
        self, _languages
    ):
        user_id = self.account().create("music-home", "password-123")["id"]
        self.db.execute("ALTER TABLE libraries ADD COLUMN sort_order INTEGER DEFAULT 0")
        self.db.execute(
            "UPDATE libraries SET type='music',name='Allowed Music',sort_order=1 WHERE id='allowed'"
        )
        self.db.execute(
            "UPDATE libraries SET type='music',name='Hidden Music',sort_order=0 WHERE id='hidden'"
        )
        self.db.execute(
            "INSERT INTO libraries(id,name,type,scan_state,last_scan_finished_at,directory,sort_order) "
            "VALUES(?,?,?,?,?,?,?)",
            ("music-first", "First Music", "music", "ready", None, None, 2),
        )
        for library_id in ("allowed", "music-first"):
            self.db.execute(
                "INSERT INTO user_library_access VALUES(?,?,?)",
                (user_id, library_id, "now"),
            )
        self.db.execute(
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)"
        )

        def insert_entity(
            entity_id, library_id, parent_id, entity_type, relative_path=None
        ):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    library_id,
                    parent_id,
                    entity_type,
                    relative_path or entity_id,
                    None,
                    None,
                    None,
                    1 if entity_type == "track" else None,
                    "2026",
                    "2026",
                ),
            )

        def insert_music_album(library_id, artist_id, release_id, track_id, title):
            insert_entity(artist_id, library_id, None, "artist")
            insert_entity(release_id, library_id, artist_id, "release")
            insert_entity(track_id, library_id, release_id, "track")
            self.db.execute(
                "INSERT INTO media_files VALUES(?,?,?,?,?)",
                (f"file-{track_id}", track_id, f"{track_id}.flac", "media", 2_000),
            )
            titles[release_id] = title

        titles = {}
        insert_music_album(
            "allowed",
            "album-artist",
            "favorite-release",
            "favorite-track",
            "Album Favorite",
        )
        insert_music_album(
            "music-first",
            "first-album-artist",
            "first-release",
            "first-track",
            "First Album",
        )
        for index in range(18):
            entity_id = f"favorite-artist-{index:02d}"
            insert_entity(entity_id, "allowed", None, "artist")
            titles[entity_id] = f"Artist {index:02d}"
        insert_entity("cross-library-artist", "music-first", None, "artist")
        titles["cross-library-artist"] = "Aardvark Artist"
        titles["favorite-track"] = "Aardvark Track"
        titles["favorite-release"] = "Aardvark Album"
        insert_entity("favorite-movie", "allowed", None, "movie")
        titles["favorite-movie"] = "Movie Favorite"
        insert_entity("hidden-artist", "hidden", None, "artist")
        titles["hidden-artist"] = "Hidden Artist"

        favorite_ids = [
            "favorite-release",
            "favorite-track",
            "cross-library-artist",
            *(f"favorite-artist-{index:02d}" for index in range(18)),
            "favorite-movie",
            "hidden-artist",
        ]
        for entity_id in favorite_ids:
            self.db.execute(
                "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
                (user_id, entity_id, 1, 0, 0, 0, 0, None, "2026"),
            )

        catalog = self.catalog()
        catalog.metadata = lambda _user_id, entity_id, _language: {
            "metadata": {"title": titles.get(entity_id, entity_id)}
        }
        with (
            patch.object(catalog, "_home_discovery_items", return_value=[]),
            patch.object(catalog, "home_continue_watching", return_value=[]),
            patch.object(catalog, "home_next_up", return_value=[]),
        ):
            home = catalog._home_uncached(
                user_id,
                "en",
                {"allowed", "music-first"},
            )

        favorite_music = home["favoriteMusic"]
        expected_names = sorted(
            [
                "Aardvark Album",
                "Aardvark Artist",
                "Aardvark Track",
                *(f"Artist {index:02d}" for index in range(18)),
            ],
            key=str.casefold,
        )[:18]
        self.assertEqual([item["name"] for item in favorite_music], expected_names)
        self.assertEqual(len(favorite_music), 18)
        self.assertEqual(
            {item["type"] for item in favorite_music}, {"artist", "release", "track"}
        )
        self.assertIn("music-first", {item["libraryId"] for item in favorite_music})
        self.assertNotIn("favorite-movie", {item["id"] for item in favorite_music})
        self.assertNotIn("hidden-artist", {item["id"] for item in favorite_music})
        self.assertEqual(
            [row["libraryId"] for row in home["libraryRows"]],
            ["music-first", "allowed"],
        )
        self.assertTrue(all(row["variant"] == "square" for row in home["libraryRows"]))
        self.assertEqual(
            [item["type"] for row in home["libraryRows"] for item in row["items"]],
            ["release", "release"],
        )

    def test_argon_session_revocation_and_legacy_password_upgrade(self):
        account = self.account()
        created = account.create("local", "password-123")
        session = account.create_session(created["id"])
        self.assertEqual(
            account.authenticate_token(session["token"])["id"], created["id"]
        )
        account.revoke(session["token"])
        self.assertIsNone(account.authenticate_token(session["token"]))

        user_session = account.create_session(created["id"])
        account.revoke_user(created["id"])
        self.assertIsNone(account.authenticate_token(user_session["token"]))

        legacy_id = "legacy-id"
        self.db.execute(
            "INSERT INTO users VALUES(?,?,?,?,0)",
            (
                legacy_id,
                "legacy",
                password_hasher.hash(hashlib.sha256(b"legacy-pass").hexdigest()),
                "argon2id-sha256",
            ),
        )
        self.assertEqual(
            account.authenticate_password("legacy", "legacy-pass")["id"], legacy_id
        )
        self.assertEqual(
            self.db.execute(
                "SELECT password_scheme FROM users WHERE id=?", (legacy_id,)
            )[0][0],
            "argon2id",
        )

    def test_change_password_validates_atomically_rehashes_and_revokes_sessions(self):
        account = self.account()
        created = account.create("change-password", "password-123")
        first_session = account.create_session(created["id"])
        second_session = account.create_session(created["id"])
        original_hash = self.db.execute(
            "SELECT password FROM users WHERE id=?", (created["id"],)
        )[0][0]

        with self.assertRaises(ValueError):
            account.change_password(
                created["id"], "wrong-password", "new-password", "new-password"
            )
        with self.assertRaises(ValueError):
            account.change_password(created["id"], "password-123", "short", "short")
        with self.assertRaises(ValueError):
            account.change_password(
                created["id"], "password-123", "new-password", "different-password"
            )

        self.assertEqual(
            self.db.execute("SELECT password FROM users WHERE id=?", (created["id"],))[
                0
            ][0],
            original_hash,
        )
        self.assertIsNotNone(account.authenticate_token(first_session["token"]))
        self.assertIsNotNone(account.authenticate_token(second_session["token"]))

        account.change_password(
            created["id"], "password-123", "new-password", "new-password"
        )

        self.assertIsNone(account.authenticate_token(first_session["token"]))
        self.assertIsNone(account.authenticate_token(second_session["token"]))
        self.assertEqual(
            account.authenticate_password("change-password", "new-password")["id"],
            created["id"],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT password_scheme FROM users WHERE id=?", (created["id"],)
            )[0][0],
            "argon2id",
        )

    def test_change_password_accepts_wrapped_legacy_current_password(self):
        account = self.account()
        legacy_id = "legacy-change-password"
        self.db.execute(
            "INSERT INTO users VALUES(?,?,?,?,0)",
            (
                legacy_id,
                "legacy-change-password",
                password_hasher.hash(hashlib.sha256(b"legacy-pass").hexdigest()),
                "argon2id-sha256",
            ),
        )

        account.change_password(
            legacy_id, "legacy-pass", "legacy-new-pass", "legacy-new-pass"
        )

        self.assertEqual(
            account.authenticate_password("legacy-change-password", "legacy-new-pass")[
                "id"
            ],
            legacy_id,
        )
        self.assertEqual(
            self.db.execute(
                "SELECT password_scheme FROM users WHERE id=?", (legacy_id,)
            )[0][0],
            "argon2id",
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en", "ja"])
    def test_permissions_and_field_level_language_fallback(self, _languages):
        account = self.account().create("viewer", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        metadata = self.catalog().metadata(account["id"], "movie", "ja")["metadata"]
        self.assertEqual(metadata["title"], "Japanese")
        self.assertEqual(metadata["overview"], "English overview")
        self.assertEqual(metadata["trailers"][0]["url"], "https://youtube.com/ja")
        # Provider metadata alone is not publishable: image endpoints expose
        # only artwork with a verified local cache file.
        self.assertNotIn("Primary", metadata["images"])
        with self.assertRaises(HTTPException) as hidden:
            self.catalog().require_library(account["id"], "hidden")
        self.assertEqual(hidden.exception.status_code, 404)
        with self.assertRaises(HTTPException) as unsupported:
            self.catalog().metadata(account["id"], "movie", "fr")
        self.assertEqual(unsupported.exception.status_code, 400)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en", "ja"])
    def test_legacy_projection_without_text_fields_falls_back_to_metadata_cache(
        self, _languages
    ):
        account = self.account().create("legacy-projection", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        self.db.execute("CREATE TABLE catalog_entity_summary(entity_id TEXT)")
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie",
                "ja",
                json.dumps(
                    {
                        "title": "Legacy Japanese",
                        "images": {"Primary": {"url": "legacy.jpg"}},
                    }
                ),
            ),
        )

        metadata = self.catalog().metadata(account["id"], "movie", "ja")["metadata"]

        self.assertEqual(metadata["title"], "Japanese")
        self.assertEqual(metadata["overview"], "English overview")
        self.assertEqual(metadata["trailers"][0]["url"], "https://youtube.com/ja")

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en", "ja"])
    def test_projection_with_language_code_overview_falls_back_to_metadata_cache(
        self, _languages
    ):
        account = self.account().create("stale-projection", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        self.db.execute("CREATE TABLE catalog_entity_summary(entity_id TEXT)")
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie",
                "ja",
                json.dumps(
                    {
                        "title": "Japanese",
                        "overview": "eng",
                        "images": {"Primary": {"url": "poster.jpg"}},
                        "_catalogItemProjectionSchema": 1,
                    }
                ),
            ),
        )

        metadata = self.catalog().metadata(account["id"], "movie", "ja")["metadata"]

        self.assertEqual(metadata["overview"], "English overview")

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_ready_projection_sanitizes_lastfm_boilerplate(self, _languages):
        account = self.account().create("lastfm-projection", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        self.db.execute("CREATE TABLE catalog_entity_summary(entity_id TEXT)")
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie",
                "en",
                json.dumps(
                    {
                        "title": "English",
                        "overview": "Read more on Last.fm",
                        "description": "Artist details Read more on Last.fm.",
                        "images": {"Primary": {"url": "poster.jpg"}},
                        "providers": {
                            "lastfm": {"wiki": {"summary": "Read more on Last.fm"}}
                        },
                        "_catalogItemProjectionSchema": 2,
                    }
                ),
            ),
        )

        metadata = self.catalog().metadata(account["id"], "movie", "en")["metadata"]

        self.assertIsNone(metadata["overview"])
        self.assertEqual(metadata["description"], "Artist details")
        self.assertIsNone(metadata["providers"]["lastfm"]["wiki"]["summary"])

    def test_legacy_lastfm_projection_sanitizes_attribution_without_namespace(self):
        attribution = (
            "User-contributed text is available under the Creative Commons By-SA "
            "License; additional terms may apply."
        )
        sanitized = _sanitize_projected_lastfm(
            {
                "overview": f"Artist bio <p>{attribution}</p>",
                "description": f"Artist details {attribution}  ",
                "images": {},
            }
        )

        self.assertEqual(sanitized["overview"], "Artist bio")
        self.assertEqual(sanitized["description"], "Artist details")

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en", "ja"])
    @patch("app.catalog.MetadataReadService.schedule_music_cache_repair")
    def test_music_projection_uses_locale_fallback_in_db_and_preloaded_paths(
        self, schedule_repair, _languages
    ):
        account = self.account().create("music-fallback", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "artist",
                "allowed",
                None,
                "artist",
                "Artist",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            ("artist", "musicbrainz", "artist", "mb-artist", 1),
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            ("artist", "lastfm", "artist", "lastfm-artist", 0),
        )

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

        cache("musicbrainz", "mb-artist", "", {"title": "Neutral artist"})
        cache(
            "lastfm",
            "lastfm-artist",
            "ja",
            {
                "overview": "Read more on Last.fm",
                "images": [
                    {
                        "type": "Primary",
                        "url": "https://lastfm-img.freetls.fastly.net/artist.jpg",
                        "language": None,
                    }
                ],
            },
        )
        cache(
            "lastfm",
            "lastfm-artist",
            "en",
            {"overview": "English biography"},
        )
        self.db.execute("CREATE TABLE catalog_entity_summary(entity_id TEXT)")
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "artist",
                "ja",
                json.dumps(
                    {
                        "title": "Neutral artist",
                        "overview": "Read more on Last.fm",
                        "images": {},
                        "_catalogItemProjectionSchema": 2,
                    }
                ),
            ),
        )

        catalog = self.catalog()
        database_value = catalog.metadata(account["id"], "artist", "ja")["metadata"]

        context = _CatalogReadContext(catalog, account["id"])
        token = catalog._read_context.set(context)
        try:
            catalog._preload_projected_metadata(account["id"], ["artist"], "ja")
            preloaded_value = catalog.metadata(account["id"], "artist", "ja")[
                "metadata"
            ]
        finally:
            catalog._read_context.reset(token)

        self.assertEqual(database_value["title"], "Neutral artist")
        self.assertEqual(database_value["overview"], "English biography")
        self.assertEqual(preloaded_value["title"], "Neutral artist")
        self.assertEqual(preloaded_value["overview"], "English biography")
        self.assertEqual(schedule_repair.call_count, 2)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    @patch("app.catalog.MetadataReadService.resolve_public")
    def test_preloaded_empty_projection_rehydrates_ready_artwork(
        self, resolve_public, _languages
    ):
        account = self.account().create("projection-artwork", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        self.db.execute("CREATE TABLE catalog_entity_summary(entity_id TEXT)")
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "movie",
                "en",
                json.dumps(
                    {
                        "title": "English",
                        "images": {},
                        "_catalogItemProjectionSchema": 2,
                    }
                ),
            ),
        )
        resolve_public.return_value = {
            "metadata": {
                "images": {
                    "Primary": {
                        "url": "/api/catalog/items/movie/images/Primary?language=en&v=ready"
                    }
                }
            }
        }

        catalog = self.catalog()
        context = _CatalogReadContext(catalog, account["id"])
        token = catalog._read_context.set(context)
        try:
            catalog._preload_projected_metadata(account["id"], ["movie"], "en")
            metadata = catalog.metadata(account["id"], "movie", "en")["metadata"]
        finally:
            catalog._read_context.reset(token)

        self.assertEqual(
            metadata["images"]["Primary"]["url"],
            "/api/catalog/items/movie/images/Primary?language=en&v=ready",
        )
        resolve_public.assert_called_once()

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    @patch("app.catalog.MetadataReadService.resolve_public")
    def test_projected_audio_metadata_exposes_local_primary_artwork(
        self, resolve_public, _languages
    ):
        account = self.account().create("local-audio-artwork", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "album",
                "allowed",
                None,
                "release",
                "Album",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute("CREATE TABLE catalog_entity_summary(entity_id TEXT)")
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        self.db.execute(
            "CREATE TABLE catalog_read_model_status(id INTEGER PRIMARY KEY,state TEXT)"
        )
        self.db.execute("INSERT INTO catalog_read_model_status VALUES(1,'ready')")
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                "album",
                "en",
                json.dumps(
                    {
                        "title": "Album",
                        "images": {},
                        "_catalogItemProjectionSchema": 2,
                    }
                ),
            ),
        )
        resolve_public.return_value = {"metadata": {"images": {}}}
        catalog = self.catalog()
        with patch.object(
            catalog,
            "local_artwork",
            return_value=(Path("cached-cover.webp"), "L5D@blur"),
        ):
            metadata = catalog.metadata(account["id"], "album", "en")["metadata"]

        self.assertEqual(
            metadata["images"]["Primary"]["url"],
            "/api/catalog/items/album/images/Primary?language=en&v=cached-cover",
        )
        self.assertEqual(metadata["images"]["Primary"]["blurHash"], "L5D@blur")
        resolve_public.assert_called_once()

    def test_track_serialization_removes_numeric_filename_prefix_from_cached_title(
        self,
    ):
        account = self.account().create("audio-title-prefix", "password-123")
        row = (
            "track",
            "allowed",
            None,
            "track",
            "Album/1.01. Track title.flac",
            None,
            None,
            None,
            "2026",
            "2026",
        )

        value = self.catalog()._serialize(
            account["id"],
            row,
            {
                "title": "1.01. Track title",
                "tracks": [{"title": "1.01. Track title"}],
            },
        )

        self.assertEqual(value["name"], "Track title")
        self.assertEqual(value["metadata"]["title"], "Track title")
        self.assertEqual(value["metadata"]["tracks"][0]["title"], "Track title")

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en", "ja"])
    def test_progress_marks_played_at_ninety_percent(self, _languages):
        account = self.account().create("progress", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        state = self.catalog().update_progress(
            account["id"], "movie", {"positionSeconds": 90, "durationSeconds": 100}
        )
        self.assertTrue(state["played"])
        self.assertEqual(state["playCount"], 1)
        self.assertEqual(state["positionSeconds"], 0)
        self.assertIsNone(state["playedPercentage"])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_progress_is_ignored_when_watch_history_is_disabled(self, _languages):
        account = self.account().create("progress-disabled", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        self.db.execute(
            "INSERT INTO account_preferences(user_id,watch_history_enabled) VALUES(?,0)",
            (account["id"],),
        )

        state = self.catalog().update_progress(
            account["id"], "movie", {"positionSeconds": 90, "durationSeconds": 100}
        )

        self.assertFalse(state["played"])
        self.assertEqual(state["positionSeconds"], 0)
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM user_item_state WHERE user_id=?",
                (account["id"],),
            )[0][0],
            0,
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_audio_play_start_counts_each_playback_instance_once(self, _languages):
        account = self.account().create("audio-play-start", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.db.execute(
            "CREATE TABLE user_play_events(user_id TEXT,entity_id TEXT,playback_instance_id TEXT,started_at TEXT,PRIMARY KEY(user_id,playback_instance_id))"
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "artist-1",
                "allowed",
                None,
                "artist",
                "Artist",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "release-1",
                "allowed",
                "artist-1",
                "release",
                "Album",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "track-1",
                "allowed",
                "release-1",
                "track",
                "01.flac",
                None,
                1,
                None,
                1,
                "2026",
                "2026",
            ),
        )

        catalog = self.catalog()
        first = catalog.record_play_start(
            account["id"], "track-1", {"playbackInstanceId": "instance-1"}
        )
        duplicate = catalog.record_play_start(
            account["id"], "track-1", {"playbackInstanceId": "instance-1"}
        )
        replay = catalog.record_play_start(
            account["id"], "track-1", {"playbackInstanceId": "instance-2"}
        )

        self.assertEqual(first["playCount"], 1)
        self.assertEqual(duplicate["playCount"], 1)
        self.assertEqual(replay["playCount"], 2)
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM user_play_events WHERE user_id=?",
                (account["id"],),
            )[0][0],
            2,
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_audio_play_start_does_not_mutate_when_history_is_disabled(
        self, _languages
    ):
        account = self.account().create("audio-play-disabled", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.db.execute(
            "INSERT INTO account_preferences(user_id,watch_history_enabled) VALUES(?,0)",
            (account["id"],),
        )
        self.db.execute(
            "CREATE TABLE user_play_events(user_id TEXT,entity_id TEXT,playback_instance_id TEXT,started_at TEXT,PRIMARY KEY(user_id,playback_instance_id))"
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "track-disabled",
                "allowed",
                None,
                "track",
                "01.flac",
                None,
                None,
                None,
                1,
                "2026",
                "2026",
            ),
        )

        state = self.catalog().record_play_start(
            account["id"], "track-disabled", {"playbackInstanceId": "instance-1"}
        )

        self.assertFalse(state["played"])
        self.assertEqual(state["playCount"], 0)
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM user_play_events WHERE user_id=?",
                (account["id"],),
            )[0][0],
            0,
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_explicit_watched_state_remains_available_when_history_is_disabled(
        self, _languages
    ):
        account = self.account().create("manual-disabled", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        self.db.execute(
            "INSERT INTO account_preferences(user_id,watch_history_enabled) VALUES(?,0)",
            (account["id"],),
        )

        state = self.catalog().update_state(account["id"], "movie", {"played": True})

        self.assertTrue(state["played"])
        self.assertEqual(state["playCount"], 1)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_clear_watch_history_preserves_favorites_and_follow_targets(
        self, _languages
    ):
        account = self.account().create("clear-history", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.seed_item()
        self.db.execute("CREATE TABLE user_follow_targets(user_id TEXT,entity_id TEXT)")
        self.db.execute(
            "INSERT INTO user_follow_targets VALUES(?,?)", (account["id"], "movie")
        )
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (account["id"], "movie", 1, 1, 3, 40, 100, "played", "updated"),
        )
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (account["id"], "other", 0, 1, 2, 20, 100, "played", "updated"),
        )
        self.db.execute(
            "CREATE TABLE catalog_user_summary(user_id TEXT,entity_id TEXT,played_leaf_count INTEGER)"
        )
        self.db.execute(
            "INSERT INTO catalog_user_summary VALUES(?,?,?)",
            (account["id"], "movie", 1),
        )
        self.db.execute(
            "CREATE TABLE catalog_user_rollups(user_id TEXT,entity_id TEXT,favorite INTEGER,played INTEGER,play_count INTEGER,played_leaf_count INTEGER,unplayed_leaf_count INTEGER,position_seconds REAL,duration_seconds REAL,last_played_at TEXT,updated_at TEXT)"
        )
        self.db.execute(
            "INSERT INTO catalog_user_rollups VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (account["id"], "movie", 1, 1, 3, 1, 0, 40, 100, "played", "updated"),
        )
        self.db.execute(
            "INSERT INTO catalog_user_rollups VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (account["id"], "other", 0, 1, 2, 1, 1, 20, 100, "played", "updated"),
        )

        self.catalog().clear_watch_history(account["id"])

        state = self.db.read_execute(
            "SELECT favorite,played,play_count,position_seconds,duration_seconds,last_played_at FROM user_item_state WHERE user_id=? AND entity_id=?",
            (account["id"], "movie"),
        )[0]
        self.assertEqual(state, (1, 0, 0, 0.0, 0.0, None))
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM user_follow_targets WHERE user_id=?",
                (account["id"],),
            )[0][0],
            1,
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM catalog_user_summary WHERE user_id=?",
                (account["id"],),
            )[0][0],
            0,
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM user_item_state WHERE user_id=? AND favorite=0",
                (account["id"],),
            )[0][0],
            0,
        )
        legacy = self.db.read_execute(
            "SELECT favorite,played,play_count,played_leaf_count,unplayed_leaf_count,position_seconds,duration_seconds,last_played_at FROM catalog_user_rollups WHERE user_id=? AND entity_id=?",
            (account["id"], "movie"),
        )[0]
        self.assertEqual(legacy, (1, 0, 0, 0, 1, 0.0, 0.0, None))
        self.assertEqual(
            self.db.read_execute(
                "SELECT COUNT(*) FROM catalog_user_rollups WHERE user_id=? AND favorite=0",
                (account["id"],),
            )[0][0],
            0,
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_parent_state_cascades_and_unwatch_clears_descendant_progress(
        self, _languages
    ):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()

        catalog.update_state(
            user_id,
            "episode-1",
            {"positionSeconds": 25, "durationSeconds": 100},
        )
        catalog.update_state(user_id, "series-1", {"played": True})

        for entity_id in (
            "series-1",
            "season-1",
            "episode-1",
            "episode-2",
            "episode-10",
            "episode-unset",
        ):
            state = catalog._state(user_id, entity_id)
            self.assertTrue(state["played"], entity_id)
            self.assertEqual(state["positionSeconds"], 0, entity_id)
        self.assertEqual(catalog._state(user_id, "series-1")["unplayedItemCount"], 0)

        catalog.update_state(user_id, "series-1", {"played": False})
        for entity_id in (
            "series-1",
            "season-1",
            "episode-1",
            "episode-2",
            "episode-10",
            "episode-unset",
        ):
            state = catalog._state(user_id, entity_id)
            self.assertFalse(state["played"], entity_id)
            self.assertEqual(state["positionSeconds"], 0, entity_id)
        self.assertEqual(catalog._state(user_id, "series-1")["unplayedItemCount"], 4)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_all_playable_children_mark_each_ancestor_watched(self, _languages):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()

        for entity_id in ("episode-1", "episode-2", "episode-10", "episode-unset"):
            catalog.update_state(user_id, entity_id, {"played": True})

        self.assertTrue(catalog._state(user_id, "season-1")["played"])
        self.assertTrue(catalog._state(user_id, "series-1")["played"])
        self.assertEqual(catalog._state(user_id, "series-1")["unplayedItemCount"], 0)
        self.assertEqual(catalog._state(user_id, "series-1")["playCount"], 1)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_parent_state_reports_permission_filtered_unplayed_count(self, _languages):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        self.assertEqual(catalog._state(user_id, "series-1")["unplayedItemCount"], 4)
        self.assertIsNone(catalog._state(user_id, "episode-1")["playedPercentage"])

        with self.assertRaises(HTTPException) as invalid:
            catalog.update_state(user_id, "episode-1", {"positionSeconds": "nan"})
        self.assertEqual(invalid.exception.status_code, 400)

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_episode_serialization_tolerates_missing_series_metadata(self, _languages):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        original_metadata = catalog.metadata

        def metadata(user, entity_id, language):
            if entity_id == "series-1":
                raise HTTPException(404, "Metadata not found.")
            return original_metadata(user, entity_id, language)

        catalog.metadata = metadata
        result = catalog.list_items(user_id, "allowed", "en", parent_id="season-1")
        self.assertTrue(result["items"])
        self.assertIsNone(result["items"][0]["seriesPrimaryImage"])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_episode_rows_include_their_series_title(self, _languages):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, "episode-1", 0, 0, 0, 25, 100, "2026-01-01", "2026-01-01"),
        )

        home = catalog.home(user_id, "en")

        self.assertEqual(home["continueWatching"][0]["seriesName"], "series 1")
        self.assertEqual(home["nextUp"], [])
        self.assertEqual(
            catalog.home_continue_watching(user_id, "en"),
            home["continueWatching"],
        )
        self.assertEqual(catalog.home_next_up(user_id, "en"), home["nextUp"])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_rows_use_completion_frontier_and_exclude_partial_next(
        self, _languages
    ):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, "episode-1", 0, 1, 1, 0, 100, "2026-01-01", "2026-01-01"),
        )
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, "episode-2", 0, 0, 0, 1, 100, "2026-01-02", "2026-01-02"),
        )

        self.assertEqual(
            [item["id"] for item in catalog.home_continue_watching(user_id, "en")],
            ["episode-2"],
        )
        self.assertEqual(catalog.home_next_up(user_id, "en"), [])

        self.db.execute(
            "UPDATE user_item_state SET played=1,position_seconds=0,last_played_at=?,updated_at=? WHERE user_id=? AND entity_id=?",
            ("2026-01-03", "2026-01-03", user_id, "episode-2"),
        )
        next_up = catalog.home_next_up(user_id, "en")
        self.assertEqual([item["id"] for item in next_up], ["episode-10"])

        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "episode-11",
                "allowed",
                "season-1",
                "episode",
                "Example/Season 1/Episode 11",
                1,
                11,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, "episode-10", 0, 1, 1, 0, 100, "2026-01-04", "2026-01-04"),
        )
        self.assertEqual(
            [item["id"] for item in catalog.home_next_up(user_id, "en")],
            ["episode-11"],
        )
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, "episode-11", 0, 1, 1, 0, 100, "2026-01-05", "2026-01-05"),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "hidden-next-episode",
                "hidden",
                "season-1",
                "episode",
                "Example/Season 1/Hidden Episode 12",
                1,
                12,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.assertEqual(catalog.home_next_up(user_id, "en"), [])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_next_up_requires_published_candidate(self, _languages):
        user_id = self.seed_series_hierarchy()
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, "episode-1", 0, 1, 1, 0, 100, "2026-01-01", "2026-01-01"),
        )
        self.db.execute(
            "CREATE TABLE catalog_entity_summary(entity_id TEXT PRIMARY KEY)"
        )
        catalog._read_model_ready = lambda: True

        self.assertEqual(catalog.home_next_up(user_id, "en"), [])
        self.db.execute("INSERT INTO catalog_entity_summary VALUES(?)", ("episode-2",))
        self.assertEqual(
            [item["id"] for item in catalog.home_next_up(user_id, "en")],
            ["episode-2"],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_next_up_finds_episode_21_after_episode_20(self, _languages):
        """Return episode 21 after episode 20 is marked played."""
        user_id = self.seed_series_hierarchy()
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "episode-20",
                "allowed",
                "season-1",
                "episode",
                "Example/Season 1/Episode 20",
                1,
                20,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "episode-21",
                "allowed",
                "season-1",
                "episode",
                "Example/Season 1/Episode 21",
                1,
                21,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        self.add_play_state(user_id, "episode-20", "2026-02-01")
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)

        self.assertEqual(
            [item["id"] for item in catalog.home_next_up(user_id, "en")],
            ["episode-21"],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_next_up_searches_past_more_than_36_empty_series(self, _languages):
        """Keep eligible series visible past the former 36-series cutoff."""
        user_id = self.seed_series_hierarchy()
        self.add_play_state(user_id, "episode-1", "2026-12-31T23:58:00")
        for index in range(37):
            episode_id = self.add_series_episodes(
                user_id, f"empty-series-{index:02d}", [1]
            )[0]
            self.add_play_state(user_id, episode_id, f"2026-12-31T23:59:{index:02d}")
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)

        self.assertEqual(
            [item["id"] for item in catalog.home_next_up(user_id, "en")],
            ["episode-2"],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_next_up_filters_inaccessible_and_non_episode_states_before_sample(
        self, _languages
    ):
        """Exclude inaccessible and non-episode history before sampling."""
        user_id = self.seed_series_hierarchy()
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "movie-state",
                "allowed",
                None,
                "movie",
                "Movie",
                None,
                None,
                None,
                None,
                "2026",
                "2026",
            ),
        )
        hidden_episode = self.add_series_episodes(
            user_id, "hidden-series", [1, 2], library_id="hidden", grant=False
        )[0]
        self.add_play_state(user_id, "movie-state", "2026-03-03")
        self.add_play_state(user_id, hidden_episode, "2026-03-02")
        self.add_play_state(user_id, "episode-1", "2026-03-01")
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)

        with patch("app.catalog.HOME_NEXT_UP_STATE_SAMPLE_LIMIT", 1):
            next_up = catalog.home_next_up(user_id, "en")

        self.assertEqual([item["id"] for item in next_up], ["episode-2"])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_next_up_filters_played_and_unpublished_before_candidate_limit(
        self, _languages
    ):
        """Filter played and unpublished episodes before the candidate limit."""
        user_id = self.seed_series_hierarchy()
        episode_ids = self.add_series_episodes(
            user_id, "boundary-series", range(1, 131)
        )
        self.add_play_state(user_id, episode_ids[0], "2026-03-01")
        for episode_id in episode_ids[1:65]:
            self.add_play_state(user_id, episode_id, "2025-01-01")
        self.db.execute(
            "CREATE TABLE catalog_entity_summary(entity_id TEXT PRIMARY KEY)"
        )
        for episode_id in episode_ids[1:65] + [episode_ids[129]]:
            self.db.execute(
                "INSERT INTO catalog_entity_summary VALUES(?)", (episode_id,)
            )
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)
        catalog._read_model_ready = lambda: True

        self.assertEqual(
            [item["id"] for item in catalog.home_next_up(user_id, "en")],
            [episode_ids[129]],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_next_up_orders_recent_results_with_stable_ties(self, _languages):
        """Order by completion time and resolve ties deterministically."""
        user_id = self.seed_series_hierarchy()
        self.add_play_state(user_id, "episode-1", "2026-01-02")
        for series_id in ("tie-z", "tie-a"):
            episode_ids = self.add_series_episodes(user_id, series_id, [1, 2])
            self.add_play_state(user_id, episode_ids[0], "2026-01-01")
        newest_ids = self.add_series_episodes(user_id, "newest-series", [1, 2])
        self.add_play_state(user_id, newest_ids[0], "2026-01-03")
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)

        self.assertEqual(
            [item["id"] for item in catalog.home_next_up(user_id, "en")],
            [newest_ids[1], "episode-2", "tie-a-episode-2", "tie-z-episode-2"],
        )

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_next_up_uses_one_query_and_caps_output_at_18(self, _languages):
        """Use one query and limit the result to 18 series."""
        user_id = self.account().create("next-up-query-count", "password-123")["id"]
        episode_ids = []
        for index in range(24):
            series_episode_ids = self.add_series_episodes(
                user_id, f"query-series-{index:02d}", [1, 2]
            )
            episode_ids.append(series_episode_ids[1])
            self.add_play_state(
                user_id,
                series_episode_ids[0],
                f"2026-04-{index + 1:02d}T00:00:00",
            )
        catalog = self.catalog()
        catalog._read_model_ready = lambda: False
        catalog.metadata = lambda _user_id, _entity_id, _language: {"metadata": {}}
        catalog._home_series_name = lambda _user_id, _language, _series_id, _names: None
        catalog._serialize = lambda _user_id, row, _metadata, **_kwargs: {"id": row[0]}

        with patch.object(self.db, "execute", wraps=self.db.execute) as execute:
            result = catalog.home_next_up(user_id, "en")

        self.assertLessEqual(execute.call_count, 5)
        self.assertEqual(
            sum(
                "WITH completed_episode_sample" in call.args[0]
                for call in execute.call_args_list
            ),
            1,
        )
        self.assertEqual(len(result), 18)
        self.assertEqual(result[0]["id"], episode_ids[-1])

    @patch("app.catalog.MetadataLanguageSettings.get", return_value=["en"])
    def test_home_continue_includes_sub_two_percent_progress_and_orders_latest(
        self, _languages
    ):
        user_id = self.account().create("home-progress", "password-123")["id"]
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)", (user_id, "allowed", "now")
        )
        for entity_id, path in (("movie-old", "Old"), ("movie-new", "New")):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    "allowed",
                    None,
                    "movie",
                    path,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
        for state in (
            (user_id, "movie-old", 0, 0, 0, 1, 100, "2026-01-01", "2026-01-01"),
            (user_id, "movie-new", 0, 0, 0, 0.1, 100, "2026-01-02", "2026-01-02"),
        ):
            self.db.execute(
                "INSERT INTO user_item_state VALUES(?,?,?,?,?,?,?,?,?)", state
            )
        catalog = self.catalog()
        self.patch_catalog_metadata(catalog)
        self.assertEqual(
            [item["id"] for item in catalog.home_continue_watching(user_id, "en")],
            ["movie-new", "movie-old"],
        )

    def test_music_artist_detail_includes_appearances_tracks_and_related_artists(self):
        account = self.account().create("music-user", "password-123")
        self.db.execute(
            "INSERT INTO user_library_access VALUES(?,?,?)",
            (account["id"], "allowed", "now"),
        )
        self.db.execute(
            "CREATE TABLE music_artist_credits(track_id TEXT NOT NULL, artist_id TEXT NOT NULL, credit_order INTEGER NOT NULL, credited_name TEXT NOT NULL, PRIMARY KEY(track_id,artist_id))"
        )

        def insert_entity(entity_id, library_id, parent_id, entity_type, path):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity_id,
                    library_id,
                    parent_id,
                    entity_type,
                    path,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )

        insert_entity("artist-main", "allowed", None, "artist", "Main Artist")
        insert_entity("artist-feature", "allowed", None, "artist", "Feature Artist")
        insert_entity("artist-other", "allowed", None, "artist", "Other Artist")
        insert_entity("artist-hidden", "hidden", None, "artist", "Hidden Artist")
        insert_entity("release-main", "allowed", "artist-main", "release", "Main")
        insert_entity(
            "release-appears", "allowed", "artist-other", "release", "Appears"
        )
        insert_entity("track-main", "allowed", "release-main", "track", "Main/01.mp3")
        insert_entity(
            "track-appears", "allowed", "release-appears", "track", "Appears/01.mp3"
        )
        for values in (
            ("track-main", "artist-main", 0, "Main Artist"),
            ("track-main", "artist-feature", 1, "Feature Artist"),
            ("track-appears", "artist-main", 0, "Main Artist"),
            ("track-appears", "artist-feature", 1, "Feature Artist"),
            ("track-appears", "artist-other", 2, "Other Artist"),
            ("track-main", "artist-hidden", 2, "Hidden Artist"),
        ):
            self.db.execute("INSERT INTO music_artist_credits VALUES(?,?,?,?)", values)
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            ("artist-main", "musicbrainz", "artist", "mb-main", 1),
        )
        credits = [
            {"id": "mb-main", "name": "Main Artist", "joinPhrase": " feat. "},
            {"id": "mb-feature", "name": "Feature Artist"},
            {"id": "mb-hidden", "name": "Hidden Artist"},
        ]
        for entity, provider_type, provider_id in (
            ("artist-feature", "artist", "mb-feature"),
            ("artist-hidden", "artist", "mb-hidden"),
            ("release-main", "release", "mb-release"),
            ("track-main", "recording", "mb-recording"),
        ):
            self.db.execute(
                "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
                (entity, "musicbrainz", provider_type, provider_id, 1),
            )
        for entity_type, provider_id in (
            ("release", "mb-release"),
            ("track", "mb-recording"),
        ):
            self.db.execute(
                "INSERT INTO metadata_cache VALUES(?,?,?,?,?,?,?)",
                (
                    "musicbrainz",
                    entity_type,
                    provider_id,
                    "",
                    json.dumps({"artists": credits, "_imageLanguageSchema": 3}),
                    "now",
                    "2099-01-01",
                ),
            )
        self.db.execute(
            "CREATE TABLE user_follow_targets(id TEXT PRIMARY KEY,user_id TEXT,library_id TEXT,target_type TEXT,provider TEXT,provider_id TEXT,entity_id TEXT,created_at TEXT,updated_at TEXT,UNIQUE(user_id,library_id,target_type,provider,provider_id))"
        )

        follow_state = self.catalog().update_state(
            account["id"], "artist-main", {"following": True}
        )
        self.assertTrue(follow_state["following"])

        result = self.catalog().music_artist_detail(account["id"], "artist-main", "en")

        self.assertEqual(result["artist"]["id"], "artist-main")
        self.assertTrue(result["artist"]["userState"]["following"])
        self.assertEqual([value["id"] for value in result["albums"]], ["release-main"])
        self.assertEqual(
            [value["id"] for value in result["appearsIn"]], ["release-appears"]
        )
        self.assertEqual(
            {value["id"] for value in result["tracks"]},
            {"track-main", "track-appears"},
        )
        self.assertEqual(
            [value["id"] for value in result["relatedArtists"]],
            ["artist-feature", "artist-other"],
        )
        self.assertNotIn(
            "artist-hidden", {value["id"] for value in result["relatedArtists"]}
        )
        compact_result = self.catalog().music_artist_detail(
            account["id"], "artist-main", "en", include_tracks=False
        )
        self.assertEqual(compact_result["trackCount"], 2)
        self.assertEqual(compact_result["tracks"], [])
        queue_result = self.catalog().music_artist_tracks(
            account["id"], "artist-main", "en"
        )
        self.assertEqual(queue_result["trackCount"], 2)
        self.assertEqual(
            {value["id"] for value in queue_result["tracks"]},
            {"track-main", "track-appears"},
        )
        provider_id_result = self.catalog().music_artist_detail(
            account["id"], "mb-main", "en"
        )
        self.assertEqual(provider_id_result["artist"]["id"], "artist-main")
        self.assertEqual(
            [value["id"] for value in provider_id_result["appearsIn"]],
            ["release-appears"],
        )
        album = self.catalog().music_album_detail(account["id"], "release-main", "en")
        local_credits = [
            {"id": "artist-main", "name": "Main Artist", "joinPhrase": " feat. "},
            {"id": "artist-feature", "name": "Feature Artist"},
            {"name": "Hidden Artist"},
        ]
        self.assertEqual(album["album"]["artistCredits"], local_credits)
        self.assertEqual(album["tracks"][0]["artistCredits"], local_credits)
        self.assertEqual(album["album"]["metadata"]["artists"], credits)


if __name__ == "__main__":
    unittest.main()
