import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.database import DatabaseHandler
from app.metadata_services import MetadataReadService
from app.models.metadata import IMAGE_LANGUAGE_SCHEMA


class _Settings:
    @staticmethod
    def get():
        return ["en"]

    @staticmethod
    def prefer_no_language_for_backdrop():
        return False


class HistoricalMusicTest(unittest.TestCase):
    def test_music_reads_union_lastfm_tags_and_preserve_provider_namespace(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler("sqlite", {}, str(Path(directory) / "db.sqlite"))
            database.execute(
                "CREATE TABLE metadata_cache(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,payload TEXT,PRIMARY KEY(provider,entity_type,provider_id,locale))"
            )
            try:
                musicbrainz = {
                    "title": "Artist",
                    "overview": "Authoritative overview",
                    "tags": ["rock"],
                    "provider": "musicbrainz",
                    "providerId": "mb-artist",
                    "ids": [{"provider": "musicbrainz", "id": "mb-artist"}],
                    "images": [],
                }
                lastfm = {
                    "title": "Artist",
                    "overview": "Richer Last.fm overview",
                    "tags": ["indie", "rock"],
                    "provider": "lastfm",
                    "providerId": "name:artist",
                    "ids": [{"provider": "lastfm", "id": "name:artist"}],
                    "images": [],
                    "providers": {
                        "lastfm": {
                            "url": "https://www.last.fm/music/Artist",
                            "stats": {"listeners": 10},
                            "wiki": {
                                "content": 'Cached biography <a href="https://www.last.fm/music/Artist/+wiki">Read more on Last.fm</a>.'
                            },
                        }
                    },
                }
                for provider, provider_id, value in (
                    ("musicbrainz", "mb-artist", musicbrainz),
                    ("lastfm", "name:artist", lastfm),
                ):
                    value = {
                        **value,
                        "_imageLanguageSchema": IMAGE_LANGUAGE_SCHEMA,
                    }
                    database.execute(
                        "INSERT INTO metadata_cache VALUES(?,?,?,?,?)",
                        (provider, "artist", provider_id, "en", json.dumps(value)),
                    )
                with patch(
                    "app.metadata_services.MetadataLanguageSettings",
                    return_value=_Settings(),
                ):
                    result = MetadataReadService(database).resolve_raw(
                        "artist",
                        [
                            {"provider": "musicbrainz", "id": "mb-artist"},
                            {"provider": "lastfm", "id": "name:artist"},
                        ],
                        "en",
                    )
                self.assertEqual(result["overview"], "Authoritative overview")
                self.assertEqual(result["tags"], ["rock", "indie"])
                self.assertEqual(
                    result["providers"]["lastfm"]["stats"]["listeners"], 10
                )
                self.assertEqual(
                    result["providers"]["lastfm"]["wiki"]["content"],
                    "Cached biography",
                )
            finally:
                database.close()

    def test_cached_lastfm_artist_bio_sanitizes_attribution(self):
        attribution = (
            "User-contributed text is available under the Creative Commons By-SA "
            "License; additional terms may apply."
        )
        database = DatabaseHandler("sqlite", {}, ":memory:")
        database.execute(
            "CREATE TABLE metadata_cache(provider TEXT,entity_type TEXT,provider_id TEXT,locale TEXT,payload TEXT,PRIMARY KEY(provider,entity_type,provider_id,locale))"
        )
        database.execute(
            "INSERT INTO metadata_cache VALUES(?,?,?,?,?)",
            (
                "lastfm",
                "artist",
                "name:artist",
                "en",
                json.dumps(
                    {
                        "title": "Artist",
                        "overview": f"Cached overview {attribution}",
                        "description": f"Cached description {attribution}",
                        "provider": "lastfm",
                        "providerId": "name:artist",
                        "ids": [{"provider": "lastfm", "id": "name:artist"}],
                        "images": [],
                        "providers": {
                            "lastfm": {
                                "wiki": {
                                    "summary": f"Cached summary {attribution}",
                                    "content": f"Cached content {attribution}",
                                }
                            }
                        },
                        "_imageLanguageSchema": IMAGE_LANGUAGE_SCHEMA,
                    }
                ),
            ),
        )
        try:
            with patch(
                "app.metadata_services.MetadataLanguageSettings",
                return_value=_Settings(),
            ):
                result = MetadataReadService(database).resolve_raw(
                    "artist",
                    [{"provider": "lastfm", "id": "name:artist"}],
                    "en",
                )
        finally:
            database.close()

        self.assertEqual(result["overview"], "Cached overview")
        self.assertEqual(result["description"], "Cached description")
        self.assertEqual(
            result["providers"]["lastfm"]["wiki"],
            {"summary": "Cached summary", "content": "Cached content"},
        )


if __name__ == "__main__":
    unittest.main()
