import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream import client_routes
from app import utaite_metadata
from app.catalog import Catalog
from app.database import DatabaseHandler
from app.metadata_plugins import set_enabled
from app.metadata_services import MetadataIngestService
from app.models.metadata import MetadataCache, MetadataLanguageSettings
from app.providers import MetadataService, MusicBrainzClient
from fastapi import FastAPI
from fastapi.testclient import TestClient

_MBID = "425ea6b5-766d-4fe6-baf5-fd14cda7bceb"
_OTHER_MBID = "aea6ccea-deb0-44bb-886e-d91aa4c358bf"
_UTAITE_ID = 33269
_PROFILE = "https://utaitedb.net/Ar/33269"


def _relation(resource, kind="other databases"):
    return {"type": kind, "url": {"resource": resource}}


def _musicbrainz(*relations, artist_id=_MBID):
    return {"id": artist_id, "name": "Synthetic Artist", "relations": list(relations)}


def _source_fixture():
    # Synthetic names/links using the upstream field shapes, not a live response.
    return {
        "id": _UTAITE_ID,
        "artistType": "Vocalist",
        "names": [
            {"language": "Japanese", "value": "歌い手"},
            {"language": "Romaji", "value": "Utaite"},
            {"language": "English", "value": "Singer"},
            {"language": "English", "value": " singer "},
            {"language": "Unspecified", "value": "Not imported"},
            {"language": ["Japanese"], "value": "Not imported"},
        ],
        "webLinks": [{"category": "Official", "url": "https://artist.example/"}],
        "mainPicture": {"url": "https://images.example/never-fetched"},
        "lyrics": "Never imported",
    }


class UtaiteMetadataTest(unittest.TestCase):
    def setUp(self):
        db = DatabaseHandler("sqlite", {}, ":memory:")
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE metadata_settings(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT)"
        )
        self.enterContext(patch("app.config.Config")).return_value.database = db
        set_enabled("utaitedb", True)

    def test_relationship_gate_rejects_names_ambiguous_or_other_artist(self):
        for payload in (
            _musicbrainz(),
            _musicbrainz(_relation(_PROFILE, kind="social network")),
            _musicbrainz({**_relation(_PROFILE), "ended": True}),
            _musicbrainz(_relation(_PROFILE), artist_id=_OTHER_MBID),
            _musicbrainz(
                _relation(_PROFILE), _relation("https://utaitedb.net/Ar/1269")
            ),
            _musicbrainz(_relation("https://utaitedb.net.example/Ar/33269")),
            _musicbrainz(_relation("https://utaitedb.net/S/33269")),
        ):
            with self.subTest(payload=payload):
                self.assertIsNone(utaite_metadata.linked_artist_id(payload, _MBID))
        self.assertEqual(
            utaite_metadata.linked_artist_id(
                _musicbrainz(_relation(_PROFILE), _relation(_PROFILE + "/")), _MBID
            ),
            _UTAITE_ID,
        )

    def test_optional_artist_names_and_links_are_fetched_once_and_never_followed(self):
        calls = []

        def upstream(request):
            calls.append(str(request.url))
            self.assertNotIn("authorization", request.headers)
            self.assertEqual(request.url.params["fields"], "Names")
            return httpx.Response(200, json=_source_fixture())

        with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
            lookup = utaite_metadata.ArtistLookup(http)
            enrichment = lookup.get(_UTAITE_ID)
            enrichment["aliases"].clear()
            enrichment = lookup.get(_UTAITE_ID)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("https://utaitedb.net/api/artists/33269?"))
        self.assertEqual(
            enrichment,
            {
                "source": "utaitedb",
                "artistId": _UTAITE_ID,
                "profileUrl": _PROFILE,
                "aliases": [
                    {"name": "歌い手", "language": "ja"},
                    {"name": "Utaite", "language": "ja-Latn"},
                    {"name": "Singer", "language": "en"},
                ],
            },
        )

    def test_group_data_is_tied_to_exact_id_not_matching_name(self):
        def upstream(request):
            artist_id = int(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(
                200,
                json={
                    "id": artist_id,
                    "artistType": "Group" if artist_id == 1269 else "Vocalist",
                    "name": "Same Name",
                    "names": [{"language": "English", "value": f"Alias {artist_id}"}],
                },
            )

        with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
            lookup = utaite_metadata.ArtistLookup(http)
            self.assertEqual(lookup.get(1269)["aliases"][0]["name"], "Alias 1269")
            self.assertEqual(
                lookup.get(_UTAITE_ID)["aliases"][0]["name"], f"Alias {_UTAITE_ID}"
            )

    def test_bad_responses_do_not_enrich_and_are_cached(self):
        for fixture in (
            lambda: httpx.Response(404),
            lambda: httpx.Response(
                302, headers={"Location": "https://elsewhere.example/"}
            ),
            lambda: httpx.Response(200, content=b"not-json"),
            lambda: httpx.Response(200, json={**_source_fixture(), "id": 1269}),
            lambda: httpx.Response(200, json={**_source_fixture(), "mergedTo": 1269}),
            lambda: httpx.Response(200, content=b"x" * 140000),
            lambda: httpx.Response(200, json={**_source_fixture(), "deleted": True}),
        ):
            with self.subTest(fixture=fixture):
                upstream = Mock(return_value=fixture())

                with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
                    lookup = utaite_metadata.ArtistLookup(http)
                    self.assertIsNone(lookup.get(_UTAITE_ID))
                    self.assertIsNone(lookup.get(_UTAITE_ID))
                upstream.assert_called_once()

    def test_timeout_and_rate_limit_do_not_break_musicbrainz(self):
        for rate_limited in (False, True):
            if rate_limited:
                upstream = Mock(
                    return_value=httpx.Response(429, headers={"Retry-After": "120"})
                )
            else:
                upstream = Mock(side_effect=httpx.ReadTimeout("fixture timeout"))

            with (
                self.subTest(rate_limited=rate_limited),
                httpx.Client(transport=httpx.MockTransport(upstream)) as http,
                patch.object(
                    utaite_metadata, "artist_lookup", utaite_metadata.ArtistLookup(http)
                ) as lookup,
                patch.object(
                    MusicBrainzClient,
                    "_request",
                    return_value=_musicbrainz(_relation(_PROFILE)),
                ),
            ):
                musicbrainz = MusicBrainzClient()
                result = MetadataService._normalize(
                    "musicbrainz",
                    musicbrainz,
                    "artist",
                    _MBID,
                    musicbrainz.details("artist", _MBID, ""),
                )
                self.assertEqual(result["title"], "Synthetic Artist")
                self.assertNotIn("providers", result)
                if rate_limited:
                    self.assertIsNone(lookup.get(1269))
                upstream.assert_called_once()

    def test_opt_in_and_unlinked_artist_never_request_utaite(self):
        for enabled, payload, expected_includes in (
            (False, _musicbrainz(_relation(_PROFILE)), "aliases+tags"),
            (True, _musicbrainz(artist_id=_OTHER_MBID), "aliases+tags+url-rels"),
        ):
            set_enabled("utaitedb", enabled)
            with (
                self.subTest(enabled=enabled),
                patch.object(
                    MusicBrainzClient, "_request", return_value=payload
                ) as request,
                patch.object(utaite_metadata.artist_lookup, "get") as fetch,
            ):
                MusicBrainzClient().details("artist", _MBID, "")
                request.assert_called_once_with(
                    f"/artist/{_MBID}", {"inc": expected_includes}
                )
                fetch.assert_not_called()


class UtaiteCatalogIntegrationTest(unittest.TestCase):
    def test_artist_api_preserves_local_title_and_identity_on_refresh_and_rollback(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            database_path = Path(directory) / "metadata.db"
            project = Path(__file__).resolve().parents[2]
            config = AlembicConfig(str(project / "alembic.ini"))
            config.set_main_option("script_location", str(project / "migrations"))
            config.set_main_option("sqlalchemy.url", f"sqlite:///{database_path}")
            command.upgrade(config, "head")
            db = DatabaseHandler("sqlite", {}, str(database_path))
            stack.callback(db.close)
            stack.enter_context(patch("app.config.Config")).return_value.database = db
            db.execute(
                "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
                "VALUES('music','Music','music',?,'now','now')",
                (directory,),
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path,created_at,updated_at) "
                "VALUES('local-artist','music','artist','Tagged Name','now','now')"
            )
            db.write_many(
                (
                    (
                        (
                            "INSERT INTO entity_provider_ids(entity_id,provider,identifier_type,provider_id,is_primary) "
                            "VALUES('local-artist',?,'artist',?,?)"
                        ),
                        (provider, provider_id, primary),
                    )
                    for provider, provider_id, primary in (
                        ("local", "local-artist", 0),
                        ("musicbrainz", _MBID, 1),
                    )
                )
            )
            cache = MetadataCache.__new__(MetadataCache)
            cache.db = db
            cache.put(
                "local",
                "artist",
                "local-artist",
                "",
                {"title": "Tagged Name", "tags": ["local-tag"]},
            )
            service = MetadataService()
            service.cache = cache
            catalog = Catalog.__new__(Catalog)
            catalog.db = db
            catalog.allowed_libraries = lambda _user: {"music"}
            catalog._read_model_ready = lambda: True
            calls = []
            unavailable = False

            def upstream(request):
                calls.append(request.url)
                if unavailable:
                    return httpx.Response(429, headers={"Retry-After": "120"})
                return httpx.Response(200, json=_source_fixture())

            app = FastAPI()
            app.include_router(client_routes.router)
            with (
                httpx.Client(transport=httpx.MockTransport(upstream)) as http,
                patch.object(
                    MusicBrainzClient,
                    "_request",
                    side_effect=lambda *_: _musicbrainz(_relation(_PROFILE)),
                ),
                patch.object(MetadataLanguageSettings, "get", return_value=["en"]),
                patch.object(client_routes, "catalog", catalog),
                patch.object(
                    client_routes,
                    "_require_account",
                    return_value=({"id": "listener"}, None),
                ),
                TestClient(app) as client,
            ):
                ingest = MetadataIngestService(service, background_assets=False)
                lookup = utaite_metadata.ArtistLookup(http)
                previous_projection = None
                for flag, fetch, unavailable, has_utaite in (
                    (True, True, False, True),
                    (True, False, False, True),
                    (True, True, True, True),
                    (False, True, False, True),
                ):
                    if unavailable:
                        lookup = utaite_metadata.ArtistLookup(http)
                    set_enabled("utaitedb", flag)
                    with patch.object(utaite_metadata, "artist_lookup", lookup):
                        ingest.ingest_locales(
                            "musicbrainz", "artist", _MBID, ["en"], force=fetch
                        )
                        response = client.get(
                            "/api/catalog/music/artists/local-artist?language=en"
                        )
                    self.assertEqual(response.status_code, 200, response.text)
                    metadata = response.json()["artist"]["metadata"]
                    self.assertEqual(metadata["title"], "Tagged Name")
                    self.assertIn("local-tag", metadata["tags"])
                    if flag:
                        self.assertEqual(
                            metadata["images"]["Primary"]["provider"], "utaitedb"
                        )
                    else:
                        self.assertEqual(metadata["images"], {})
                    utaite = (
                        metadata.get("providers", {})
                        .get("musicbrainz", {})
                        .get("utaitedb")
                    )
                    if has_utaite:
                        self.assertEqual(utaite["source"], "utaitedb")
                        self.assertEqual(utaite["profileUrl"], _PROFILE)
                    else:
                        self.assertIsNone(utaite)
                    raw = db.execute(
                        "SELECT payload FROM catalog_item_projection WHERE entity_id='local-artist' AND locale='en'"
                    )[0][0]
                    projected = json.loads(raw)
                    if previous_projection is not None and has_utaite:
                        self.assertEqual(projected, previous_projection)
                    previous_projection = projected
                self.assertEqual(len(calls), 2)
                self.assertEqual(
                    db.execute(
                        "SELECT provider,provider_id FROM entity_provider_ids ORDER BY provider"
                    ),
                    [("local", "local-artist"), ("musicbrainz", _MBID)],
                )
