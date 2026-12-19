import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream import client_routes
from app.catalog import Catalog
from app.database import DatabaseHandler
from app.library import LibraryScanner, LibraryStore
from app.models.account import Account
from app.models.metadata import IMAGE_LANGUAGE_SCHEMA, MetadataLanguageSettings
from app.notifications import FollowService
from fastapi import FastAPI
from fastapi.testclient import TestClient


class _SuccessfulIngest:
    @staticmethod
    def locales():
        return ["en"]

    @staticmethod
    def provider_locales(_provider, _entity_type):
        return [""]

    @staticmethod
    def ingest_locales(_provider, _entity_type, provider_id, _locales, **_kwargs):
        return {"": {"title": f"Provider {provider_id}"}}


class MusicArtistCreditsTest(unittest.TestCase):
    def setUp(self):
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        for statement in (
            "CREATE TABLE library_entities(id TEXT PRIMARY KEY, library_id TEXT NOT NULL, parent_id TEXT, entity_type TEXT NOT NULL, relative_path TEXT, season_number INTEGER, episode_number INTEGER, episode_end_number INTEGER, disc_number INTEGER, track_number INTEGER, created_at TEXT, updated_at TEXT, match_status TEXT DEFAULT 'unresolved', match_confidence REAL, match_method TEXT, UNIQUE(library_id, entity_type, relative_path))",
            "CREATE TABLE entity_provider_ids(entity_id TEXT, provider TEXT, identifier_type TEXT, provider_id TEXT, is_primary INTEGER, PRIMARY KEY(entity_id, provider, identifier_type))",
            "CREATE TABLE music_artist_credits(track_id TEXT NOT NULL, artist_id TEXT NOT NULL, credit_order INTEGER NOT NULL, credited_name TEXT NOT NULL, PRIMARY KEY(track_id, artist_id))",
            "CREATE TABLE metadata_cache(provider TEXT, entity_type TEXT, provider_id TEXT, locale TEXT, payload TEXT, fetched_at TEXT, expires_at TEXT)",
        ):
            self.db.execute(statement)
        store = LibraryStore.__new__(LibraryStore)
        store.db = self.db
        self.scanner = LibraryScanner(store)
        self.scanner._publish_root = lambda _root_id: None
        self.scanner._flush_publications = lambda: None
        self.scanner._music_artist_entities = {}

    def tearDown(self):
        self.db.close()

    def _entities(self):
        return self.db.execute(
            "SELECT id,entity_type,parent_id,relative_path FROM library_entities ORDER BY entity_type,relative_path"
        )

    def _seed_track(self):
        album_artist = self.scanner._entity("library-1", None, "artist", "Album Artist")
        release = self.scanner._entity("library-1", album_artist, "release", "Album")
        track = self.scanner._entity(
            "library-1",
            release,
            "track",
            "Album/01 - Track.mp3",
            disc_number=1,
            track_number=1,
        )
        self.scanner._music_local_metadata[album_artist] = {
            "title": "Album Artist",
            "albumArtist": "Album Artist",
        }
        self.scanner._music_local_metadata[release] = {
            "albumArtist": "Album Artist",
            "artists": [{"name": "Album Artist"}],
        }
        return album_artist, release, track

    def _materialize(self, album_artist, release, track, *, provider_id=None):
        resolved = [{"name": "Guest Artist"}]
        if provider_id:
            resolved = [{"id": provider_id, "name": "Guest Artist"}]
        self.scanner._materialize_music_artist_credits(
            "library-1",
            album_artist,
            release,
            [
                {
                    "entity_id": track,
                    "local": {
                        "artists": [
                            {"name": "Album Artist"},
                            {"name": "Guest Artist"},
                        ],
                        "contributingArtists": [
                            {"name": "Guest Artist"},
                            {"name": "Album Artist"},
                        ],
                    },
                    "resolved_artists": resolved,
                }
            ],
            {
                "": {
                    "artists": [
                        {"id": "mb-album", "name": "Album Artist"},
                        {"id": "mb-guest", "name": "Guest Artist"},
                    ]
                }
            },
            _SuccessfulIngest(),
            "job-1",
            lambda: False,
        )

    def test_provider_credits_reuse_album_artist_and_dedupe(self):
        album_artist, release, track = self._seed_track()

        self._materialize(album_artist, release, track)

        artists = self.db.execute(
            "SELECT id,relative_path FROM library_entities WHERE entity_type='artist' ORDER BY relative_path"
        )
        self.assertEqual(
            artists,
            [
                (album_artist, "Album Artist"),
                (self.scanner._music_artist_entities["guest artist"], "Guest Artist"),
            ],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT artist_id,credit_order,credited_name FROM music_artist_credits WHERE track_id=? ORDER BY credit_order",
                (track,),
            ),
            [
                (album_artist, 0, "Album Artist"),
                (
                    self.scanner._music_artist_entities["guest artist"],
                    1,
                    "Guest Artist",
                ),
            ],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT provider,provider_id FROM entity_provider_ids WHERE entity_id=? ORDER BY provider",
                (album_artist,),
            ),
            [("local", album_artist), ("musicbrainz", "mb-album")],
        )

        self._materialize(album_artist, release, track)
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM library_entities WHERE entity_type='artist'"
            )[0][0],
            2,
        )
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM music_artist_credits WHERE track_id=?",
                (track,),
            )[0][0],
            2,
        )

    def test_missing_path_prune_keeps_a_guest_until_the_last_track_is_removed(self):
        album_artist, release, track = self._seed_track()
        self._materialize(album_artist, release, track)
        guest = self.scanner._music_artist_entities["guest artist"]
        self.scanner._scan_complete = True
        self.scanner._scan_seen_ids.clear()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            album = root / "Album"
            album.mkdir()
            audio = album / "01 - Track.mp3"
            audio.touch()
            self.assertEqual(
                self.scanner._prune_missing_entities("library-1", root), set()
            )
            self.assertEqual(
                len(
                    self.db.execute(
                        "SELECT track_id FROM music_artist_credits WHERE artist_id=?",
                        (guest,),
                    )
                ),
                1,
            )
            audio.unlink()
            self.assertEqual(
                self.scanner._prune_missing_entities("library-1", root), {track}
            )
            self.scanner._remove_orphan_music_artists("library-1")
            self.assertFalse(
                self.db.execute("SELECT id FROM library_entities WHERE id=?", (guest,))
            )

    def test_provider_id_later_attaches_to_existing_local_artist(self):
        album_artist, release, track = self._seed_track()
        self.scanner._music_artist_entities = {}
        self.scanner._materialize_music_artist_credits(
            "library-1",
            album_artist,
            release,
            [
                {
                    "entity_id": track,
                    "local": {
                        "artists": [
                            {"name": "Album Artist"},
                            {"name": "Guest Artist"},
                        ]
                    },
                }
            ],
            None,
            _SuccessfulIngest(),
            "job-1",
            lambda: False,
        )
        guest_id = self.scanner._music_artist_entities["guest artist"]

        self.scanner._music_artist_entities = {}
        self._materialize(album_artist, release, track, provider_id="mb-guest")

        self.assertEqual(
            self.db.execute(
                "SELECT id FROM library_entities WHERE relative_path='Guest Artist'"
            )[0][0],
            guest_id,
        )
        self.assertEqual(
            self.db.execute(
                "SELECT provider_id FROM entity_provider_ids WHERE entity_id=? AND provider='musicbrainz'",
                (guest_id,),
            ),
            [("mb-guest",)],
        )

    def test_orphan_credited_artist_is_removed_after_final_credit(self):
        album_artist, release, track = self._seed_track()
        self._materialize(album_artist, release, track)
        guest_id = self.scanner._music_artist_entities["guest artist"]
        self.db.execute(
            "DELETE FROM music_artist_credits WHERE track_id=? AND artist_id=?",
            (track, guest_id),
        )

        self.scanner._remove_orphan_music_artists("library-1")

        self.assertNotIn((guest_id, "artist", None, "Guest Artist"), self._entities())
        self.assertIn((album_artist, "artist", None, "Album Artist"), self._entities())

    def test_repair_materializes_release_track_credits_without_provider_requests(self):
        album_artist, release, track = self._seed_track()
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT, locale TEXT, payload TEXT)"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            (track, "musicbrainz", "recording", "mb-recording", 1),
        )
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                release,
                "en",
                json.dumps(
                    {
                        "albumArtist": "Album Artist",
                        "artists": [{"id": "mb-album", "name": "Album Artist"}],
                        "tracks": [
                            {
                                "id": "mb-recording",
                                "position": 1,
                                "disc": 1,
                                "artists": [
                                    {"id": "mb-album", "name": "Album Artist"},
                                    {"id": "mb-guest", "name": "Guest Artist"},
                                ],
                                "contributingArtists": [
                                    {"id": "mb-guest", "name": "Guest Artist"},
                                    {"id": "mb-album", "name": "Album Artist"},
                                ],
                            }
                        ],
                    }
                ),
            ),
        )

        repaired = self.scanner.repair_music_artist_credits(
            _SuccessfulIngest(), "job-1", lambda: False
        )

        self.assertEqual(repaired, 1)
        guest_rows = self.db.execute(
            "SELECT id FROM library_entities WHERE entity_type='artist' AND relative_path=?",
            ("Guest Artist",),
        )
        self.assertEqual(len(guest_rows), 1)
        guest_id = guest_rows[0][0]
        self.assertEqual(
            self.db.execute(
                "SELECT provider_id FROM entity_provider_ids WHERE entity_id=? AND provider='musicbrainz'",
                (guest_id,),
            ),
            [("mb-guest",)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT artist_id,credit_order,credited_name FROM music_artist_credits WHERE track_id=? ORDER BY credit_order",
                (track,),
            ),
            [
                (album_artist, 0, "Album Artist"),
                (guest_id, 1, "Guest Artist"),
            ],
        )

    def test_credit_normalization_removes_joined_synthetic_artist(self):
        document = {
            "artists": [
                {"name": "Aiobahn feat. ヰ世界情緒"},
                {
                    "id": "mb-aiobahn",
                    "name": "Aiobahn",
                    "joinPhrase": " feat. ",
                },
                {"id": "mb-uisekai", "name": "ヰ世界情緒", "joinPhrase": ""},
            ],
            "contributingArtists": [
                {"id": "mb-aiobahn", "name": "Aiobahn", "joinPhrase": " feat. "},
                {"id": "mb-uisekai", "name": "ヰ世界情緒", "joinPhrase": ""},
            ],
        }

        self.assertEqual(
            self.scanner._music_document_credits(document),
            [
                {"name": "Aiobahn", "id": "mb-aiobahn", "joinPhrase": " feat. "},
                {"name": "ヰ世界情緒", "id": "mb-uisekai", "joinPhrase": ""},
            ],
        )

    def test_credit_normalization_keeps_atomic_credits_with_same_name_and_ids(self):
        document = {
            "artists": [
                {"id": "mb-one", "name": "Shared Name", "joinPhrase": " & "},
                {"id": "mb-two", "name": "Shared Name", "joinPhrase": ""},
            ]
        }

        self.assertEqual(
            self.scanner._music_document_credits(document),
            [
                {"id": "mb-one", "name": "Shared Name", "joinPhrase": " & "},
                {"id": "mb-two", "name": "Shared Name", "joinPhrase": ""},
            ],
        )

    def test_distinct_same_name_guests_keep_stable_ids_and_exact_public_links(self):
        parent, release, track_one = self._seed_track()
        track_two = self.scanner._entity("library-1", release, "track", "Album/02.mp3")
        track_both = self.scanner._entity("library-1", release, "track", "Album/03.mp3")
        track_bare = self.scanner._entity("library-1", release, "track", "Album/04.mp3")
        first = {"id": "mb-one", "name": "Same Name"}
        second = {"id": "mb-two", "name": "Same Name"}

        def materialize(credits):
            self.scanner._materialize_music_artist_credits(
                "library-1",
                parent,
                release,
                [
                    {"entity_id": track_id, "resolved_artists": values}
                    for track_id, values in credits
                ],
                None,
                _SuccessfulIngest(),
                "job-1",
                lambda: False,
                resolve_provider_metadata=False,
            )

        materialize(
            [(track_one, [first]), (track_two, [second]), (track_both, [first, second])]
        )
        previous = dict(
            self.db.execute(
                "SELECT provider_id,entity_id FROM entity_provider_ids WHERE provider='musicbrainz'"
            )
        )
        self.assertEqual(set(previous), {"mb-one", "mb-two"})
        local_a, local_b = previous["mb-one"], previous["mb-two"]
        self.assertNotEqual(local_a, local_b)
        self.assertEqual(
            self.scanner._music_artist_candidates("library-1", "Same Name"),
            sorted([local_a, local_b]),
        )
        materialize(
            [
                (track_two, [second]),
                (track_one, [first]),
                (track_both, [second, first]),
                (track_bare, [{"name": "Same Name"}]),
            ]
        )
        self.assertEqual(
            dict(
                self.db.execute(
                    "SELECT provider_id,entity_id FROM entity_provider_ids WHERE provider='musicbrainz'"
                )
            ),
            previous,
        )
        for track_id, expected in (
            (track_one, [parent, local_a]),
            (track_two, [parent, local_b]),
            (track_both, [parent, local_b, local_a]),
            (track_bare, [parent]),
        ):
            self.assertEqual(
                [
                    row[0]
                    for row in self.db.execute(
                        "SELECT artist_id FROM music_artist_credits WHERE track_id=? ORDER BY credit_order",
                        (track_id,),
                    )
                ],
                expected,
            )

        # Materializing repeated exact credits must use indexed ID lookups
        # rather than scanning every artist or repeating a checkout per track.
        with (
            patch.object(
                self.scanner,
                "_music_artist_candidates",
                wraps=self.scanner._music_artist_candidates,
            ) as by_name,
            patch.object(
                self.scanner,
                "_music_entity_by_provider_id",
                wraps=self.scanner._music_entity_by_provider_id,
            ) as by_id,
        ):
            materialize(
                [
                    (track_id, [first, second])
                    for track_id in [track_one, track_two, track_both] * 20
                ]
            )
        by_name.assert_not_called()
        self.assertEqual(by_id.call_count, 2)

        catalog = Catalog.__new__(Catalog)
        catalog.db = self.db
        catalog._context = lambda _user: None
        self.assertEqual(
            catalog._catalog_music_artist_credits(
                "user", "library-1", {"artists": [first, second]}
            ),
            [
                {"name": "Same Name", "id": local_a},
                {"name": "Same Name", "id": local_b},
            ],
        )
        self.assertEqual(
            catalog._catalog_music_artist_credits(
                "user", "library-1", {"artists": [{"name": "Same Name"}]}
            ),
            [{"name": "Same Name"}],
        )

    def test_repair_keeps_same_name_owner_and_follows_without_replacing_ids(self):
        owner = self.scanner._entity("library-1", None, "artist", "Same Name")
        release = self.scanner._entity("library-1", owner, "release", "Same Name/Album")
        track = self.scanner._entity(
            "library-1", release, "track", "Same Name/Album/01.flac"
        )
        self.scanner._replace_ids(owner, [("musicbrainz", "artist", "mb-one")])
        other = self.scanner._resolve_indexed_music_artist(
            "library-1", "Same Name", "mb-two"
        )
        followed = self.scanner._resolve_indexed_music_artist(
            "library-1", "Historical Artist", "mb-historical"
        )
        self.db.execute(
            "CREATE TABLE user_follow_targets(entity_id TEXT,target_type TEXT,provider_id TEXT)"
        )
        for entity_id, provider_id in (
            (owner, "mb-one"),
            (other, "mb-two"),
            (followed, "mb-historical"),
        ):
            self.db.execute(
                "INSERT INTO user_follow_targets VALUES(?,'artist',?)",
                (entity_id, provider_id),
            )
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT,locale TEXT,payload TEXT)"
        )
        # A historical cached credit lists an identified sibling before the
        # established same-name owner. It is not authority to transfer follows.
        payload = json.dumps(
            {
                "albumArtist": "Same Name",
                "artists": [
                    {"name": "Same Name", "id": "mb-two", "joinPhrase": " & "},
                    {"name": "Same Name", "id": "mb-one", "joinPhrase": ""},
                ],
            }
        )
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,'en',?)", (release, payload)
        )
        for _ in range(2):
            self.scanner.repair_music_artist_credits(
                _SuccessfulIngest(), "job-1", lambda: False
            )
            self.assertEqual(
                self.db.execute(
                    "SELECT parent_id FROM library_entities WHERE id=?", (release,)
                ),
                [(owner,)],
            )
            self.assertEqual(
                self.db.execute(
                    "SELECT artist_id,credited_name FROM music_artist_credits WHERE track_id=? ORDER BY credit_order",
                    (track,),
                ),
                [(owner, "Same Name"), (other, "Same Name")],
            )
            self.assertEqual(
                dict(
                    self.db.execute(
                        "SELECT entity_id,provider_id FROM entity_provider_ids WHERE provider='musicbrainz'"
                    )
                ),
                {owner: "mb-one", other: "mb-two", followed: "mb-historical"},
            )
            self.assertEqual(
                len(self.db.execute("SELECT entity_id FROM user_follow_targets")), 3
            )

    def test_repair_reparents_release_to_primary_and_removes_joined_parent(self):
        old_artist = self.scanner._entity("library-1", None, "artist", "ヰ世界情緒")
        primary_artist = self.scanner._entity("library-1", None, "artist", "Aiobahn")
        release = self.scanner._entity(
            "library-1", old_artist, "release", "Aiobahn feat. ヰ世界情緒/new world"
        )
        track = self.scanner._entity(
            "library-1",
            release,
            "track",
            "Aiobahn feat. ヰ世界情緒/new world/01. new world.flac",
            disc_number=1,
            track_number=1,
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            (primary_artist, "musicbrainz", "artist", "mb-aiobahn", 1),
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,?,?,?,?)",
            (track, "musicbrainz", "recording", "mb-recording", 1),
        )
        self.db.execute(
            "CREATE TABLE catalog_item_projection(entity_id TEXT, locale TEXT, payload TEXT)"
        )
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                release,
                "en",
                json.dumps(
                    {
                        "albumArtist": "Aiobahn",
                        "artists": [
                            {"id": "mb-aiobahn", "name": "Aiobahn"},
                            {
                                "id": "mb-uisekai",
                                "name": "ヰ世界情緒",
                                "joinPhrase": " feat. ",
                            },
                        ],
                        "contributingArtists": [
                            {"id": "mb-aiobahn", "name": "Aiobahn"},
                            {
                                "id": "mb-uisekai",
                                "name": "ヰ世界情緒",
                                "joinPhrase": " feat. ",
                            },
                        ],
                        "tracks": [
                            {
                                "id": "mb-recording",
                                "position": 1,
                                "disc": 1,
                                "artists": [
                                    {"id": "mb-aiobahn", "name": "Aiobahn"},
                                    {
                                        "id": "mb-uisekai",
                                        "name": "ヰ世界情緒",
                                        "joinPhrase": " feat. ",
                                    },
                                ],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        self.db.execute(
            "INSERT INTO catalog_item_projection VALUES(?,?,?)",
            (
                track,
                "en",
                json.dumps(
                    {
                        "artists": [{"name": "Aiobahn feat. ヰ世界情緒"}],
                        "contributingArtists": [{"name": "Aiobahn feat. ヰ世界情緒"}],
                    },
                    ensure_ascii=False,
                ),
            ),
        )

        repaired = self.scanner.repair_music_artist_credits(
            _SuccessfulIngest(), "job-1", lambda: False
        )

        self.assertEqual(repaired, 1)
        self.assertEqual(
            self.db.execute(
                "SELECT parent_id FROM library_entities WHERE id=?", (release,)
            ),
            [(primary_artist,)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT artist_id,credit_order,credited_name FROM music_artist_credits WHERE track_id=? ORDER BY credit_order",
                (track,),
            ),
            [
                (primary_artist, 0, "Aiobahn"),
                (
                    self.scanner._music_artist_entities["ヰ世界情緒"],
                    1,
                    "ヰ世界情緒",
                ),
            ],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT id FROM library_entities WHERE entity_type='artist' AND relative_path=?",
                ("Aiobahn feat. ヰ世界情緒",),
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()


class MusicArtistIdentityRoutesTest(unittest.TestCase):
    def test_album_credit_ids_open_distinct_same_name_artists(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
            root = Path(directory)
            path = root / "catalog.sqlite"
            project = Path(__file__).resolve().parents[2]
            config = AlembicConfig(str(project / "alembic.ini"))
            config.set_main_option("script_location", str(project / "migrations"))
            config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
            command.upgrade(config, "head")
            db = DatabaseHandler("sqlite", {}, str(path))
            cleanup.callback(db.close)
            db.execute(
                "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
                "VALUES('music','Music','music',?,'now','now')",
                (directory,),
            )
            store = LibraryStore.__new__(LibraryStore)
            store.db = db
            scanner = LibraryScanner(store)
            owner = scanner._resolve_indexed_music_artist(
                "music", "Same Name", "mb-one", primary=True
            )
            second_db = DatabaseHandler("sqlite", {}, str(path))
            cleanup.callback(second_db.close)
            second_store = LibraryStore.__new__(LibraryStore)
            second_store.db = second_db
            second_scanner = LibraryScanner(second_store)
            workers_ready = Barrier(2, timeout=5)

            def guest_from(worker):
                workers_ready.wait()
                return worker._resolve_indexed_music_artist(
                    "music", "Same Name", "mb-two"
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                left = pool.submit(guest_from, scanner)
                right = pool.submit(guest_from, second_scanner)
                self.assertEqual(left.result(timeout=8), right.result(timeout=8))
                expected_guest = left.result()
            self.assertNotEqual(owner, expected_guest)

            release = scanner._entity("music", owner, "release", "Artist/Album")
            track = scanner._entity("music", release, "track", "Artist/Album/01.mp3")
            db.execute(
                "INSERT INTO media_files(id,entity_id,relative_path,role) "
                "VALUES('audio',?,?,'media')",
                (track, "Artist/Album/01.mp3"),
            )
            credits = [
                {"name": "Same Name", "id": "mb-one", "joinPhrase": " & "},
                {"name": "Same Name", "id": "mb-two", "joinPhrase": ""},
            ]
            scanner._music_local_metadata[release] = {
                "title": "Album",
                "albumArtist": "Same Name",
                "artists": credits,
            }
            scanner._materialize_music_artist_credits(
                "music",
                owner,
                release,
                [{"entity_id": track}],
                None,
                _SuccessfulIngest(),
                "job",
                lambda: False,
                resolve_provider_metadata=False,
                defer_publication=True,
            )
            guest = scanner._music_entity_by_provider_id(
                "music", "artist", "artist", "mb-two"
            )
            self.assertEqual(guest, expected_guest)
            self.assertEqual(
                db.execute(
                    "SELECT id FROM library_entities WHERE entity_type='artist' AND relative_path IS NULL"
                ),
                [(guest,)],
            )
            for key, kind, identifier, provider_id, document in (
                (
                    release,
                    "release",
                    "release",
                    "mb-release",
                    {"title": "Album", "albumArtist": "Same Name", "artists": credits},
                ),
                (
                    track,
                    "track",
                    "recording",
                    "mb-recording",
                    {"title": "Track", "artists": credits},
                ),
            ):
                db.execute(
                    "INSERT INTO entity_provider_ids VALUES(?,'musicbrainz',?,?,1)",
                    (key, identifier, provider_id),
                )
                db.execute(
                    "INSERT INTO metadata_cache(provider,entity_type,provider_id,locale,payload,fetched_at,expires_at) "
                    "VALUES('musicbrainz',?,?,'',?,'now','2099-01-01')",
                    (
                        kind,
                        provider_id,
                        json.dumps(
                            {**document, "_imageLanguageSchema": IMAGE_LANGUAGE_SCHEMA}
                        ),
                    ),
                )

            accounts = Account.__new__(Account)
            accounts.db = db
            account = accounts.create("fixture-listener", "fixture-password")
            db.execute(
                "INSERT INTO user_library_access VALUES(?, 'music', 'now')",
                (account["id"],),
            )
            follows = FollowService(db)
            self.assertTrue(follows.set_for_entity(account["id"], owner, True))
            self.assertTrue(follows.set_for_entity(account["id"], guest, True))
            self.assertEqual(
                dict(
                    db.execute(
                        "SELECT entity_id,provider_id FROM user_follow_targets WHERE user_id=?",
                        (account["id"],),
                    )
                ),
                {owner: "mb-one", guest: "mb-two"},
            )

            catalog = Catalog.__new__(Catalog)
            catalog.db = db
            catalog.allowed_libraries = lambda _user: {"music"}
            catalog._read_model_ready = lambda: True
            app = FastAPI()
            app.include_router(client_routes.router)
            with (
                patch.object(client_routes, "catalog", catalog),
                patch.object(
                    client_routes,
                    "_require_account",
                    return_value=(account, None),
                ),
                patch.object(MetadataLanguageSettings, "get", return_value=["en"]),
                TestClient(app) as client,
            ):
                record = client.get(f"/api/catalog/music/albums/{release}?language=en")
                self.assertEqual(record.status_code, 200, record.text)
                payload = record.json()
                entry = payload["album"]
                self.assertEqual(
                    [
                        (credit["name"], credit.get("id"))
                        for credit in entry["artistCredits"]
                    ],
                    [("Same Name", owner), ("Same Name", guest)],
                )
                for key, album_group in ((owner, "albums"), (guest, "appearsIn")):
                    response = client.get(
                        f"/api/catalog/music/artists/{key}?language=en"
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    value = response.json()
                    self.assertEqual(value["artist"]["id"], key)
                    self.assertEqual(value["artist"]["name"], "Same Name")
                    self.assertTrue(value["artist"]["userState"]["following"])
                    self.assertEqual(
                        [item["id"] for item in value[album_group]], [release]
                    )
