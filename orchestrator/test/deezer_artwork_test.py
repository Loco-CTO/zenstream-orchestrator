import base64
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx
from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream import client_routes
from app import deezer_artwork
from app.catalog import Catalog
from app.database import DatabaseHandler
from app.metadata_services import MetadataIngestService
from app.models.metadata import MetadataCache, MetadataLanguageSettings
from app.offline_bundle import artwork_descriptors
from app.providers import MetadataService, MusicBrainzClient
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

_ENV = "ZENSTREAM_DEEZER_ARTWORK_AUTHORIZED"
_STORAGE_ENV = "ZENSTREAM_DEEZER_ARTWORK_STORAGE_AUTHORIZED"
_MBID = "425ea6b5-766d-4fe6-baf5-fd14cda7bceb"
_OTHER_MBID = "aea6ccea-deb0-44bb-886e-d91aa4c358bf"
_PROFILE = "https://www.deezer.com/en/artist/42"
_IMAGE = (
    "https://cdn-images.dzcdn.net/images/artist/"
    + "a" * 32
    + "/250x250-000000-80-0-0.png"
)
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jSJkAAAAASUVORK5CYII="
)


def _mb(*urls, artist_id=_MBID, ended=False):
    return {
        "id": artist_id,
        "name": "MusicBrainz Name",
        "relations": [
            {"type": "free streaming", "url": {"resource": url}, "ended": ended}
            for url in urls
        ],
    }


def _deezer_picture(artist_id=42, image_url=_IMAGE):
    return httpx.Response(
        200, json={"id": artist_id, "name": "Not used", "picture_medium": image_url}
    )


class DeezerArtworkTest(unittest.TestCase):
    def test_explicit_relation_only(self):
        for payload in (
            _mb(),
            _mb(_PROFILE, artist_id=_OTHER_MBID),
            _mb(_PROFILE, ended=True),
            _mb(_PROFILE, "https://www.deezer.com/artist/43"),
            _mb("https://www.deezer.com/en/album/42"),
            _mb("https://www.deezer.com.example/en/artist/42"),
            _mb("https://www.deezer.com/en/artist/0"),
            _mb("https://www.deezer.com/en/artist/9223372036854775808"),
        ):
            with self.subTest(payload=payload):
                self.assertIsNone(deezer_artwork.linked_artist_id(payload, _MBID))
        self.assertEqual(
            deezer_artwork.linked_artist_id(_mb(_PROFILE, _PROFILE + "/"), _MBID), 42
        )

    def test_bounded_fetch_uses_no_client_or_vendor_headers_and_never_stores_bytes(
        self,
    ):
        calls = []

        def upstream(request):
            calls.append(request)
            if request.url.host == "api.deezer.com":
                response = _deezer_picture()
                response.headers["Set-Cookie"] = "fixture=value; Domain=deezer.com"
                return response
            return httpx.Response(
                200, content=_PNG, headers={"Content-Type": "image/png"}
            )

        provider = deezer_artwork.DeezerArtwork(httpx.MockTransport(upstream))
        with patch.dict(os.environ, {_ENV: "0"}):
            self.assertIsNone(provider.get(42))
        self.assertEqual(calls, [])
        with patch.dict(os.environ, {_ENV: "1"}):
            for _ in range(2):
                self.assertEqual(provider.get(42), (_PNG, "image/png"))
        self.assertEqual(
            [(request.url.host, request.url.path) for request in calls],
            [
                ("api.deezer.com", "/artist/42"),
                ("cdn-images.dzcdn.net", httpx.URL(_IMAGE).path),
            ]
            * 2,
        )
        for request in calls:
            self.assertTrue(
                {"authorization", "referer", "cookie", "range"}.isdisjoint(
                    request.headers
                )
            )

    def test_bad_provider_responses_fail_closed_without_following_redirects(self):
        cases = (
            (_deezer_picture(artist_id=43), None, 1),
            (_deezer_picture(artist_id=True), None, 1),
            (_deezer_picture(image_url="https://example.invalid/artist.png"), None, 1),
            (httpx.Response(302, headers={"Location": _IMAGE}), None, 1),
            (httpx.Response(200, json={"error": {"code": 42}}), None, 1),
            (
                _deezer_picture(),
                httpx.Response(302, headers={"Location": _IMAGE + "x"}),
                2,
            ),
            (_deezer_picture(), httpx.Response(200, text="Not a raster image"), 2),
            (
                _deezer_picture(),
                httpx.Response(
                    200, content=b"bad", headers={"Content-Type": "image/png"}
                ),
                2,
            ),
        )
        for document, picture, expected_calls in cases:
            calls = []

            def upstream(request, document=document, picture=picture, calls=calls):
                calls.append(request.url)
                return document if request.url.host == "api.deezer.com" else picture

            with self.subTest(document=document, picture=picture):
                provider = deezer_artwork.DeezerArtwork(httpx.MockTransport(upstream))
                with patch.dict(os.environ, {_ENV: "1"}):
                    self.assertIsNone(provider.get(42))
                self.assertEqual(len(calls), expected_calls)

    def test_timeout_and_rate_limit_are_nonfatal(self):
        calls = []

        def timeout(request):
            raise httpx.ReadTimeout("synthetic timeout", request=request)

        def limited(request):
            calls.append(request.url)
            return httpx.Response(429, headers={"Retry-After": "60"})

        with patch.dict(os.environ, {_ENV: "1"}):
            self.assertIsNone(
                deezer_artwork.DeezerArtwork(httpx.MockTransport(timeout)).get(42)
            )
            provider = deezer_artwork.DeezerArtwork(httpx.MockTransport(limited))
            self.assertIsNone(provider.get(42))
            self.assertIsNone(provider.get(43))
        self.assertEqual(len(calls), 1)

    def test_offline_bundle_does_not_get_deezer_sources(self):
        items = [
            {"id": "a", "metadata": {"images": {"Primary": {"provider": "deezer"}}}},
            {
                "id": "b",
                "metadata": {
                    "images": {
                        "Primary": {
                            "url": "/api/catalog/items/b/images/Primary?source=deezer"
                        }
                    }
                },
            },
            {
                "id": "c",
                "metadata": {
                    "images": {
                        "Primary": {
                            "url": "/api/catalog/items/c/images/Primary?v=local"
                        }
                    }
                },
            },
        ]
        self.assertEqual(
            [entry["itemId"] for entry in artwork_descriptors(items, "en")], ["c"]
        )


class DeezerArtistRoutesTest(unittest.TestCase):
    def test_authorized_detail_and_artwork_use_only_fresh_nonconflicting_mapping(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            path = Path(directory)
            dbpath = path / "metadata.db"
            project = Path(__file__).resolve().parents[2]
            config = AlembicConfig(str(project / "alembic.ini"))
            config.set_main_option("script_location", str(project / "migrations"))
            config.set_main_option("sqlalchemy.url", f"sqlite:///{dbpath}")
            command.upgrade(config, "head")
            db = DatabaseHandler("sqlite", {}, str(dbpath))
            stack.callback(db.close)
            db.execute(
                "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
                "VALUES('music','Music','music',?,'now','now')",
                (directory,),
            )
            db.execute(
                "INSERT INTO library_entities(id,library_id,entity_type,relative_path,created_at,updated_at) "
                "VALUES('local-artist','music','artist','Tagged Name','now','now')"
            )
            db.execute(
                "INSERT INTO entity_provider_ids(entity_id,provider,identifier_type,provider_id,is_primary) "
                "VALUES('local-artist','musicbrainz','artist',?,1)",
                (_MBID,),
            )
            cache = MetadataCache.__new__(MetadataCache)
            cache.db = db
            service = MetadataService()
            service.cache = cache
            catalog = Catalog.__new__(Catalog)
            catalog.db = db
            catalog.allowed_libraries = lambda user: (
                {"music"} if user == "listener" else set()
            )
            catalog._read_model_ready = lambda: True
            calls = []

            def upstream(request):
                calls.append(request)
                if request.url.host == "api.deezer.com":
                    return _deezer_picture()
                return httpx.Response(
                    200, content=_PNG, headers={"Content-Type": "image/png"}
                )

            async def image_access(request):
                token = request.headers.get("Authorization")
                if token not in {"Bearer listener", "Bearer outsider"}:
                    raise HTTPException(401)
                return {"id": token.removeprefix("Bearer ")}

            app = FastAPI()
            app.include_router(client_routes.router)
            route = "/api/catalog/music/artists/local-artist?language=en"
            artwork = "/api/catalog/items/local-artist/images/Primary?language=en"
            with (
                patch.dict(os.environ, {_ENV: "1", _STORAGE_ENV: "0"}),
                patch.object(
                    deezer_artwork,
                    "lookup",
                    deezer_artwork.DeezerArtwork(httpx.MockTransport(upstream)),
                ),
                patch.object(
                    MusicBrainzClient, "_request", side_effect=lambda *_: _mb(_PROFILE)
                ) as musicbrainz,
                patch.object(MetadataLanguageSettings, "get", return_value=["en"]),
                patch.object(client_routes, "catalog", catalog),
                patch.object(
                    client_routes, "_require_image_access", side_effect=image_access
                ),
                patch.object(
                    client_routes,
                    "_require_account",
                    return_value=({"id": "listener"}, None),
                ),
                TestClient(app) as client,
            ):
                ingest = MetadataIngestService(service, background_assets=False)
                ingest.ingest_locales(
                    "musicbrainz", "artist", _MBID, ["en"], force=True
                )
                self.assertEqual(
                    musicbrainz.call_args.args[1]["inc"], "aliases+tags+url-rels"
                )
                self.assertEqual(calls, [])
                approved = {"Authorization": "Bearer listener"}
                source_url = artwork + "&source=deezer"
                self.assertEqual(client.get(source_url).status_code, 401)
                self.assertEqual(
                    client.get(
                        source_url, headers={"Authorization": "Bearer outsider"}
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    client.get(source_url + "&v=stale", headers=approved).status_code,
                    404,
                )
                self.assertEqual(client.get(artwork, headers=approved).status_code, 202)
                self.assertEqual(calls, [])

                details = client.get(route).json()["artist"]["metadata"]
                self.assertEqual(
                    details["images"]["Primary"],
                    {"url": source_url, "provider": "deezer"},
                )
                self.assertEqual(details["title"], "MusicBrainz Name")
                response = client.get(
                    source_url + "&w=320&token=fixture",
                    headers={
                        **approved,
                        "Referer": "https://viewer.example",
                        "Cookie": "session=secret",
                    },
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, _PNG)
                self.assertEqual(response.headers["Content-Type"], "image/png")
                self.assertEqual(response.headers["Cache-Control"], "private, no-store")
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(len(calls), 2)
                for request in calls:
                    self.assertTrue(
                        {"authorization", "referer", "cookie"}.isdisjoint(
                            request.headers
                        )
                    )
                    self.assertEqual(request.url.query, b"")
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM metadata_images"), [(0,)]
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM catalog_artwork_selection"), [(0,)]
                )
                self.assertEqual(
                    db.execute("SELECT provider,provider_id FROM entity_provider_ids"),
                    [("musicbrainz", _MBID)],
                )

                with patch.dict(os.environ, {_ENV: "0"}):
                    self.assertEqual(
                        client.get(source_url, headers=approved).status_code, 404
                    )
                    self.assertNotIn(
                        "Primary",
                        client.get(route)
                        .json()["artist"]["metadata"]
                        .get("images", {}),
                    )
                recorded = path / "metadata-cache" / "images" / "deezer"
                self.assertFalse(recorded.exists())
                with patch.dict(os.environ, {_STORAGE_ENV: "1"}):
                    written = client.get(source_url, headers=approved)
                    self.assertEqual(written.content, _PNG)
                    files = list(recorded.iterdir())
                    self.assertEqual(len(files), 1)
                    self.assertEqual(files[0].read_bytes(), _PNG)
                    self.assertEqual(files[0].suffix, ".png")
                    self.assertEqual(len(calls), 4)
                    # Ignore width and return original bytes without another lookup, even after restart.
                    with patch.object(
                        deezer_artwork,
                        "lookup",
                        deezer_artwork.DeezerArtwork(httpx.MockTransport(upstream)),
                    ):
                        reused = client.get(source_url + "&w=160", headers=approved)
                        self.assertEqual(reused.content, _PNG)
                        self.assertEqual(reused.headers["Content-Type"], "image/png")
                        self.assertEqual(
                            reused.headers["Cache-Control"], "private, no-store"
                        )
                        self.assertEqual(len(calls), 4)
                        self.assertEqual(list(recorded.iterdir()), files)
                    with patch.dict(os.environ, {_ENV: "0"}):
                        self.assertEqual(
                            client.get(source_url, headers=approved).status_code, 404
                        )
                        self.assertEqual(len(calls), 4)
                # Storage disabled: don't read the previously cached bytes.
                self.assertEqual(client.get(source_url, headers=approved).content, _PNG)
                self.assertEqual(len(calls), 6)
                self.assertEqual(list(recorded.iterdir()), files)

                cache.put(
                    "musicbrainz",
                    "artist",
                    _OTHER_MBID,
                    "",
                    {deezer_artwork.RELATION_ID_FIELD: 42},
                )
                self.assertEqual(
                    client.get(source_url, headers=approved).status_code, 404
                )
                db.execute(
                    "DELETE FROM metadata_cache WHERE provider_id=?", (_OTHER_MBID,)
                )
                db.execute(
                    "UPDATE metadata_cache SET expires_at='2000-01-01T00:00:00Z' WHERE provider_id=?",
                    (_MBID,),
                )
                self.assertEqual(
                    client.get(source_url, headers=approved).status_code, 404
                )
                self.assertEqual(len(calls), 6)

                # Prior artwork already in the canonical image selection wins.
                cache.put(
                    "musicbrainz",
                    "artist",
                    _MBID,
                    "",
                    {deezer_artwork.RELATION_ID_FIELD: 42},
                )
                self.assertEqual(
                    catalog.deezer_artist_reference("listener", "local-artist"), 42
                )
                local = path / "existing.webp"
                local.write_bytes(b"existing fixture artwork")
                for provider in ("local", "lastfm", "custom"):
                    db.execute(
                        "INSERT OR REPLACE INTO catalog_artwork_selection(entity_id,locale,image_type,provider,local_path,version,updated_at) "
                        "VALUES('local-artist','en','Primary',?,?,'existing','now')",
                        (provider, str(local)),
                    )
                    response = client.get(source_url, headers=approved)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.content, local.read_bytes())
                self.assertEqual(len(calls), 6)
