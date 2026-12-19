import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from app.catalog import Catalog
from app.catalog_read_model import CatalogReadModel
from app.database import DatabaseHandler
from app.ffmpeg_supervisor import run_ffmpeg
from app.library import LibraryScanner, LibraryStore
from app.models.account import Account
from app.models.metadata import MetadataLanguageSettings
from app.playback import ffmpeg_path, ffprobe_path
from app.providers import MetadataService, ProviderError


class MovieMoveNfoTest(unittest.TestCase):
    def test_targeted_movie_moves_keep_latest_nfo_without_changing_identity(self):
        ffmpeg = ffmpeg_path()
        if not ffmpeg or not ffprobe_path():
            self.skipTest("FFmpeg and FFprobe are required for the real movie fixture")
        with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
            root = Path(directory)
            db_path = root / "catalog.sqlite"
            project = Path(__file__).resolve().parents[2]
            config = AlembicConfig(str(project / "alembic.ini"))
            config.set_main_option("script_location", str(project / "migrations"))
            config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
            command.upgrade(config, "head")
            db = DatabaseHandler("sqlite", {}, str(db_path))
            cleanup.callback(db.close)

            media = root / "media"
            first = media / "Old folder"
            first.mkdir(parents=True)
            video_name = "Example.mp4"
            subtitle_name = "Example.en.srt"
            (first / subtitle_name).write_text(
                "1\n00:00:00,100 --> 00:00:00,500\nSynthetic subtitle\n",
                encoding="utf-8",
            )
            run_ffmpeg(
                [
                    ffmpeg,
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=red:size=160x90:rate=10",
                    "-t",
                    "2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(first / video_name),
                ],
                timeout_seconds=30,
            )

            def write_nfo(folder, title, year, provider_id=None):
                identity = (
                    f'<uniqueid type="tmdb">{provider_id}</uniqueid>'
                    if provider_id
                    else ""
                )
                (folder / "movie.nfo").write_text(
                    f"<movie><title>{title}</title><year>{year}</year>{identity}</movie>",
                    encoding="utf-8",
                )

            store = LibraryStore.__new__(LibraryStore)
            store.db = db
            library = store.create(
                "Movie move fixture", "movies", str(media), watch_enabled=False
            )
            accounts = Account.__new__(Account)
            accounts.db = db
            user = accounts.create("movie-fixture-listener", "fixture-password")["id"]
            accounts.set_library_ids(user, [library["id"]])
            catalog = Catalog.__new__(Catalog)
            catalog.db = db
            with (
                patch.object(MetadataLanguageSettings, "get", return_value=["en"]),
                patch.object(
                    MetadataService,
                    "client",
                    side_effect=ProviderError("Fixture providers disabled"),
                ),
                patch.object(LibraryScanner, "_refresh_calendar_links"),
                patch("app.trickplay.TrickplayStore.queue_pending", return_value=False),
            ):

                def scan(*folders):
                    job = store.create_job(
                        library["id"], "reconcile" if folders else "scan"
                    )
                    targets = {folder.name for folder in folders} if folders else None
                    LibraryScanner(store).scan(
                        library["id"], job["id"], targets=targets
                    )

                def assert_movie(folder, title, year):
                    self.assertEqual(
                        db.execute(
                            "SELECT id,relative_path FROM library_entities WHERE library_id=?",
                            (library["id"],),
                        ),
                        [(movie_id, folder.name)],
                    )
                    item = catalog.item(user, movie_id, "en")
                    self.assertEqual(item["name"], title)
                    self.assertEqual(item["metadata"]["year"], year)
                    primary_file = db.execute(
                        "SELECT id,relative_path FROM media_files WHERE entity_id=? AND role='media'",
                        (movie_id,),
                    )
                    self.assertEqual(
                        primary_file, [(file_id, f"{folder.name}/{video_name}")]
                    )
                    rows = db.execute(
                        "SELECT title FROM catalog_search WHERE entity_id=? AND locale='en'",
                        (movie_id,),
                    )
                    # An unrelated or fuzzy search need not have zero results;
                    # instead check there is exactly one current indexed title.
                    self.assertEqual(rows, [(title,)])
                    cached = db.execute(
                        "SELECT provider_id,payload FROM metadata_cache WHERE entity_type='movie' "
                        "AND provider='local' AND locale=''",
                    )
                    self.assertEqual(len(cached), 1)
                    self.assertEqual(cached[0][0], movie_id)
                    doc = json.loads(cached[0][1])
                    self.assertEqual(doc["providerId"], movie_id)
                    self.assertIn(
                        {
                            "provider": "local",
                            "identifierType": "movie",
                            "id": movie_id,
                        },
                        doc["ids"],
                    )
                    expected_search = catalog.search(user, title, "en", 1, 20)
                    self.assertIn(
                        movie_id, [result["id"] for result in expected_search["items"]]
                    )

                write_nfo(first, "Fixture Alpha Orchard", "2001")
                scan()
                CatalogReadModel(db).bootstrap()
                [(movie_id,)] = db.execute(
                    "SELECT id FROM library_entities WHERE library_id=?",
                    (library["id"],),
                )
                [(file_id,)] = db.execute(
                    "SELECT id FROM media_files WHERE entity_id=? AND role='media'",
                    (movie_id,),
                )
                assert_movie(first, "Fixture Alpha Orchard", "2001")
                # Editing the sidecar in place must still use the normal scan path.
                write_nfo(first, "Fixture Beta Orchard", "2002")
                scan(first)
                assert_movie(first, "Fixture Beta Orchard", "2002")

                # Leave a known manual provider association and per-user state.
                catalog.update_state(user, movie_id, {"favorite": True})
                db.execute(
                    "UPDATE library_entities SET match_method='manual' WHERE id=?",
                    (movie_id,),
                )
                db.execute(
                    "INSERT INTO entity_provider_ids VALUES(?,'tmdb','movie','42',1)",
                    (movie_id,),
                )
                second = media / "First rename"
                first.rename(second)
                scan(first, second)
                assert_movie(second, "Fixture Beta Orchard", "2002")
                self.assertTrue((second / subtitle_name).exists())

                final = media / "Second rename"
                second.rename(final)
                (final / subtitle_name).unlink()
                write_nfo(final, "Fixture Bravo Quarry", "2003", provider_id="99")
                scan(second, final)
                assert_movie(final, "Fixture Bravo Quarry", "2003")
                self.assertEqual(
                    db.execute(
                        "SELECT match_method FROM library_entities WHERE id=?",
                        (movie_id,),
                    ),
                    [("manual",)],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT provider_id FROM entity_provider_ids WHERE entity_id=? AND provider='tmdb'",
                        (movie_id,),
                    ),
                    [("42",)],
                )
                stable_item = catalog.item(user, movie_id, "en")
                self.assertTrue(stable_item["userState"]["favorite"])
                self.assertNotIn(
                    {"provider": "tmdb", "identifierType": "movie", "id": "99"},
                    stable_item["metadata"]["ids"],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT id FROM media_files WHERE entity_id=? AND role='subtitle'",
                        (movie_id,),
                    ),
                    [],
                )
