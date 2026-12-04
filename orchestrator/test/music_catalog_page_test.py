import json
import tempfile
import unittest
from contextvars import ContextVar
from pathlib import Path
from unittest.mock import Mock, patch

from app.catalog import Catalog
from app.database import DatabaseHandler


class MusicCatalogPageTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = DatabaseHandler(
            "sqlite", {}, str(Path(directory.name) / "orchestrator.db")
        )
        for statement in (
            "CREATE TABLE libraries(id TEXT PRIMARY KEY,name TEXT,type TEXT,scan_state TEXT,last_scan_finished_at TEXT,created_at TEXT)",
            "CREATE TABLE library_entities(id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT,relative_path TEXT,season_number INTEGER,episode_number INTEGER,episode_end_number INTEGER,disc_number INTEGER,track_number INTEGER,created_at TEXT,updated_at TEXT)",
            "CREATE TABLE entity_provider_ids(entity_id TEXT,provider TEXT,identifier_type TEXT,provider_id TEXT,is_primary INTEGER,PRIMARY KEY(entity_id,provider,identifier_type))",
            "CREATE TABLE metadata_cache(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,payload TEXT,PRIMARY KEY(provider,entity_type,provider_id,locale))",
            "CREATE INDEX idx_entity_provider_ids_lookup ON entity_provider_ids(provider,identifier_type,provider_id)",
            "CREATE TABLE media_files(id TEXT PRIMARY KEY,entity_id TEXT,relative_path TEXT,role TEXT,modified_ns INTEGER)",
            "CREATE TABLE catalog_entity_summary(entity_id TEXT PRIMARY KEY,library_id TEXT,parent_id TEXT,entity_type TEXT,playable_leaf_count INTEGER,media_file_count INTEGER,media_added_ns INTEGER,media_last_added_ns INTEGER,added_sort_ns INTEGER,last_added_sort_ns INTEGER,generation INTEGER,updated_at TEXT)",
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,library_id TEXT,parent_id TEXT,entity_type TEXT,payload TEXT,title_sort TEXT,rating_sort REAL,release_sort TEXT,runtime_sort REAL,updated_at TEXT,generation INTEGER,PRIMARY KEY(entity_id,locale))",
            "CREATE TABLE catalog_music_album_page(release_id TEXT,locale TEXT,library_id TEXT,artist_id TEXT,title_sort TEXT,release_sort TEXT,added_sort_ns INTEGER,last_added_sort_ns INTEGER,updated_at TEXT,PRIMARY KEY(release_id,locale))",
            "CREATE TABLE catalog_music_album_page_status(library_id TEXT PRIMARY KEY,state TEXT,generation INTEGER,updated_at TEXT,error TEXT)",
        ):
            self.db.execute(statement)
        self.db.execute(
            "INSERT INTO libraries VALUES('music','Music','music','ready',NULL,'2026')"
        )
        self.db.execute(
            "INSERT INTO catalog_music_album_page_status VALUES('music','ready',1,'2026',NULL)"
        )
        for release_id, title, added in (
            ("release-a", "Alpha", 10),
            ("release-b", "Beta", 20),
            ("release-c", "Charlie", 30),
        ):
            self.db.execute(
                "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    release_id,
                    "music",
                    "artist",
                    "release",
                    title,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "2026",
                    "2026",
                ),
            )
            self.db.execute(
                "INSERT INTO catalog_entity_summary VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    release_id,
                    "music",
                    "artist",
                    "release",
                    1,
                    1,
                    added,
                    added,
                    added,
                    added,
                    1,
                    "2026",
                ),
            )
            self.db.execute(
                "INSERT INTO catalog_item_projection VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    release_id,
                    "en",
                    "music",
                    "artist",
                    "release",
                    json.dumps({"title": title}),
                    title.casefold(),
                    0,
                    "2024",
                    0,
                    "2026",
                    1,
                ),
            )
            self.db.execute(
                "INSERT INTO catalog_music_album_page VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    release_id,
                    "en",
                    "music",
                    "artist",
                    title.casefold(),
                    "2024",
                    added,
                    added,
                    "2026",
                ),
            )
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "track-b",
                "music",
                "release-b",
                "track",
                "Beta/01.mp3",
                None,
                None,
                None,
                1,
                1,
                "2026",
                "2026",
            ),
        )
        self.db.execute(
            "INSERT INTO media_files VALUES('media-b','track-b','Beta/01.mp3','media',20)"
        )

    def tearDown(self):
        self.db.close()

    def test_page_selection_hydrates_only_selected_releases_and_batches_child_ids(self):
        catalog = Catalog.__new__(Catalog)
        catalog.db = self.db
        catalog._seed_hydration_rows = Mock()
        catalog._music_album_value = Mock(
            side_effect=lambda _user, row, _language, dates, children, **_options: {
                "id": row[0],
                "name": row[4],
                "childIds": children,
                "addedAt": dates[row[0]]["addedAt"],
            }
        )

        result = catalog._music_album_page(
            "user",
            "en",
            {"music"},
            page=2,
            page_size=1,
            sort_by="title",
            sort_order="ascending",
        )

        self.assertEqual(result["total"], 3)
        self.assertEqual([item["id"] for item in result["items"]], ["release-b"])
        self.assertEqual(result["items"][0]["childIds"], ["track-b"])
        catalog._seed_hydration_rows.assert_called_once()
        self.assertEqual(
            [row[0] for row in catalog._seed_hydration_rows.call_args.args[1]],
            ["release-b"],
        )
        catalog._music_album_value.assert_called_once()

    def test_album_page_only_reads_candidates_for_selected_artist_credits(self):
        artists = [
            ("artist-z", "music", "Quartet", "mb-shared"),
            ("artist-a", "music", "Flat Brass", "mb-shared"),
            ("artist-local", "music", "Local Artist", None),
            ("artist-shadow", "music", "Shadow Act", "artist-local"),
            ("artist-folded", "music", "  Straße  ", None),
            ("artist-ambiguous-a", "music", "Überß", None),
            ("artist-ambiguous-b", "music", "ÜBERSS", None),
            ("artist-pathless", "music", None, None),
            ("artist-pathless-ambiguous", "music", None, None),
            ("artist-named-ambiguous", "music", "Shared Credit", None),
            ("artist-invalid-local", "music", "Fallback Credit", None),
            ("artist-piano", "music", "Piano Lead", None),
            ("artist-elsewhere", "other", "Foreign Band", "mb-elsewhere"),
            ("artist-other-folded", "other", "STRASSE", None),
        ] + [(f"unused-{i}", "music", f"Unrelated {i}", None) for i in range(30)]
        for entity_id, library_id, name, provider_id in artists:
            self.db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path) "
                "VALUES(?,?,'artist',?)",
                (entity_id, library_id, name),
            )
            if provider_id:
                self.db.execute(
                    "INSERT INTO entity_provider_ids VALUES(?,'musicbrainz','artist',?,1)",
                    (entity_id, provider_id),
                )
        for entity_id, payload in (
            ("artist-pathless", json.dumps({"title": "Only Local Label"})),
            ("artist-pathless-ambiguous", json.dumps({"title": " shared credit "})),
            ("artist-invalid-local", "not-json"),
        ):
            self.db.execute(
                "INSERT INTO metadata_cache VALUES('local','artist',?,'',?)",
                (entity_id, payload),
            )
        metadata = {
            "artists": [
                {"name": "Lead", "id": "artist-local", "joinPhrase": " feat. "},
                {"name": "Guest", "id": "mb-shared"},
                {"name": "STRASSE"},
                {"name": "Überss"},
                {"name": "Piano Lead", "id": "mb-elsewhere"},
                {"name": "Foreign Band"},
                {"name": "Only Local Label"},
                {"name": "Shared Credit"},
                {"name": "Fallback Credit"},
            ]
        }
        catalog = Catalog.__new__(Catalog)
        catalog._read_context = ContextVar("read_context", default=None)
        catalog.db = self.db
        catalog.require_library = Mock(return_value={"type": "music"})
        catalog._seed_hydration_rows = Mock()
        catalog._state = Mock(return_value={})
        catalog.metadata = Mock(
            side_effect=lambda _user, release_id, _language: {
                "metadata": metadata if release_id != "release-c" else {}
            }
        )
        artist_reads = []
        execute = self.db.execute

        def track_artist_reads(sql, params=None):
            rows = execute(sql, params)
            if "library_entities artist" in sql and (
                "entity_provider_ids identity" in sql
                or "catalog_label_key(" in sql
                or "SELECT artist.id,artist.id" in sql
            ):
                artist_reads.append(len(rows))
            return rows

        with patch.object(self.db, "execute", side_effect=track_artist_reads):
            result = catalog.music_albums("user", "en", "music", page_size=2)
            self.assertEqual(
                [item["id"] for item in result["items"]], ["release-a", "release-b"]
            )
            self.assertEqual(
                [call.args[1] for call in catalog.metadata.call_args_list],
                ["release-a", "release-b"],
            )
            for item in result["items"]:
                self.assertEqual(item["metadata"]["artists"][1]["id"], "mb-shared")
                self.assertEqual(
                    item["artistCredits"],
                    [
                        {"name": "Lead", "id": "artist-local", "joinPhrase": " feat. "},
                        {"name": "Guest", "id": "artist-a"},
                        {"name": "STRASSE", "id": "artist-folded"},
                        {"name": "Überss"},
                        {"name": "Piano Lead"},
                        {"name": "Foreign Band"},
                        {"name": "Only Local Label", "id": "artist-pathless"},
                        {"name": "Shared Credit"},
                        {"name": "Fallback Credit", "id": "artist-invalid-local"},
                    ],
                )
            self.assertLessEqual(len(artist_reads), 3)
            self.assertLessEqual(sum(artist_reads), 7)

            artist_reads.clear()
            next_page = catalog.music_albums("user", "en", "music", page=2, page_size=2)
            self.assertEqual(next_page["items"][0]["artistCredits"], [])
            self.assertEqual(artist_reads, [])

    def test_page_sort_keys_match_release_and_added_order(self):
        catalog = Catalog.__new__(Catalog)
        catalog.db = self.db
        catalog._seed_hydration_rows = Mock()
        catalog._music_album_value = Mock(
            side_effect=lambda _user, row, _language, _dates, _children, **_options: {
                "id": row[0],
                "name": row[4],
            }
        )

        release_result = catalog._music_album_page(
            "user",
            "en",
            {"music"},
            page=1,
            page_size=2,
            sort_by="release",
            sort_order="descending",
        )
        added_result = catalog._music_album_page(
            "user",
            "en",
            {"music"},
            page=1,
            page_size=2,
            sort_by="added",
            sort_order="descending",
        )

        self.assertEqual(
            [item["id"] for item in release_result["items"]],
            ["release-c", "release-b"],
        )
        self.assertEqual(
            [item["id"] for item in added_result["items"]],
            ["release-c", "release-b"],
        )

    def test_incomplete_page_status_keeps_requests_page_bounded(self):
        self.db.execute(
            "UPDATE catalog_music_album_page_status SET state='queued' WHERE library_id='music'"
        )
        catalog = Catalog.__new__(Catalog)
        catalog.db = self.db
        catalog.require_library = Mock(return_value={"type": "music"})
        catalog._music_release_rows = Mock(
            side_effect=AssertionError("request-time full-library fallback")
        )
        catalog._seed_hydration_rows = Mock()
        catalog._music_album_value = Mock(
            side_effect=lambda _user, row, _language, _dates, children, **_options: {
                "id": row[0],
                "name": row[4],
                "childIds": children,
            }
        )

        result = catalog.music_albums(
            "user",
            "en",
            "music",
            page=2,
            page_size=1,
            sort_by="title",
            sort_order="ascending",
        )

        self.assertEqual([item["id"] for item in result["items"]], ["release-b"])
        catalog._music_release_rows.assert_not_called()
        catalog._music_album_value.assert_called_once()

    def test_displayed_facets_match_unicode_names_in_the_album_read_model(self):
        metadata = {
            "title": "Beta",
            "artists": [{"name": "Édith Piaf"}],
            "contributingArtists": ["STRAẞE Quartet"],
            "albumArtist": "Ökad Takt",
            "albumType": "Édition",
            "albumSecondaryTypes": ["RéÉDITION"],
            "officialRating": "Âge 12",
        }
        self.db.execute(
            "UPDATE catalog_item_projection SET payload=? WHERE entity_id='release-b'",
            (json.dumps(metadata),),
        )
        catalog = Catalog.__new__(Catalog)
        catalog.db = self.db
        catalog.require_library = Mock(return_value={"type": "music"})
        catalog._read_model_ready = Mock(return_value=True)
        catalog._seed_hydration_rows = Mock()
        catalog._music_album_value = Mock(
            side_effect=lambda _user, row, _language, _dates, _children, **_options: {
                "id": row[0]
            }
        )

        options = catalog.library_filter_options(
            "user", "en", "music", music_albums=True
        )
        for parameter, facet, label in (
            ("artists", "artists", "Édith Piaf"),
            ("artists", "artists", "STRAẞE Quartet"),
            ("artists", "artists", "Ökad Takt"),
            ("album_artists", "albumArtists", "Ökad Takt"),
            ("album_types", "albumTypes", "Édition"),
            ("album_types", "albumTypes", "RéÉDITION"),
            ("official_ratings", "officialRatings", "Âge 12"),
        ):
            with self.subTest(parameter=parameter, label=label):
                self.assertIn(label, options[facet])
                result = catalog.music_albums(
                    "user", "en", "music", **{parameter: [label]}
                )
                self.assertEqual(result["total"], 1)
                self.assertEqual(result["items"], [{"id": "release-b"}])
        result = catalog.music_albums("user", "en", "music", artists=["Édith-Piaf"])
        self.assertEqual(result["total"], 0)


if __name__ == "__main__":
    unittest.main()
