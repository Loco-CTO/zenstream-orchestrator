import base64
import hashlib
import json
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
from app import utaite_artwork
from app.catalog import Catalog
from app.database import DatabaseHandler
from app.metadata_services import MetadataIngestService
from app.models.metadata import MetadataCache, MetadataLanguageSettings
from app.offline_bundle import artwork_descriptors
from app.providers import MetadataService, MusicBrainzClient
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

_MBID = "425ea6b5-766d-4fe6-baf5-fd14cda7bceb"
_OTHER = "aea6ccea-deb0-44bb-886e-d91aa4c358bf"
_PICTURE = "https://static.utaitedb.net/Artist/42.png"
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jSJkAAAAASUVORK5CYII="
)
_MANIFEST = {
    "musicbrainzId": _MBID,
    "utaiteArtistId": 42,
    "pictureUrl": _PICTURE,
    "mime": "image/png",
    "sha256": hashlib.sha256(_PNG).hexdigest(),
    "credit": "Fixture Artist",
    "permissionReference": "Private-record-synthetic",
    "expiresOn": "2099-01-01",
}


def _env(*rows):
    return {
        utaite_artwork.MANIFEST_ENV: json.dumps(rows),
        "ZENSTREAM_UTAITE_METADATA": "0",
    }


def _artist(*, artist_id=42, picture=_PICTURE, mime="image/png"):
    return {
        "id": artist_id,
        "mainPicture": {"mime": mime, "urlOriginal": picture},
    }


def _image(content=_PNG):
    return httpx.Response(200, content=content, headers={"Content-Type": "image/png"})


class UtaiteArtworkTest(unittest.TestCase):
    def test_approval_must_be_exact_current_and_unambiguous(self):
        with patch.dict(os.environ, _env(_MANIFEST)):
            self.assertEqual(utaite_artwork.approval_for(_MBID).artist_id, 42)
            self.assertIsNone(utaite_artwork.approval_for(_OTHER))
        for rows in (
            (),
            (_MANIFEST, _MANIFEST),
            (_MANIFEST, {**_MANIFEST, "musicbrainzId": _OTHER}),
            ({**_MANIFEST, "expiresOn": "2000-01-01"},),
            ({**_MANIFEST, "permissionReference": ""},),
            ({**_MANIFEST, "pictureUrl": _PICTURE + "?signed=1"},),
            ({**_MANIFEST, "pictureUrl": _PICTURE.replace("https:", "http:")},),
            (
                {
                    **_MANIFEST,
                    "pictureUrl": "https://static.utaitedb.net.example/42.png",
                },
            ),
            ({**_MANIFEST, "sha256": "no"},),
            ({**_MANIFEST, "mime": ["image/png"]},),
            ({**_MANIFEST, "utaiteArtistId": True},),
        ):
            with self.subTest(rows=rows), patch.dict(os.environ, _env(*rows)):
                self.assertIsNone(utaite_artwork.approval_for(_MBID))

    def test_mismatch_unavailable_or_untrusted_response_never_persists(self):
        for artist, art, count in (
            (httpx.Response(200, json=_artist(artist_id=41)), None, 1),
            (httpx.Response(200, json={**_artist(), "mergedTo": 41}), None, 1),
            (
                httpx.Response(200, json=_artist(picture=_PICTURE.replace("42", "43"))),
                None,
                1,
            ),
            (httpx.Response(200, json=_artist(mime="image/jpeg")), None, 1),
            (httpx.Response(302, headers={"Location": _PICTURE}), None, 1),
            (httpx.Response(429), None, 1),
            (httpx.Response(200, json=_artist()), _image(_PNG + b"changed"), 2),
            (
                httpx.Response(200, json=_artist()),
                httpx.Response(302, headers={"Location": _PICTURE + "x"}),
                2,
            ),
        ):
            with (
                self.subTest(artist=artist, art=art, count=count),
                tempfile.TemporaryDirectory() as tmp,
                patch.dict(os.environ, _env(_MANIFEST)),
            ):
                calls = []

                def artifacts(request, calls=calls, artist=artist, art=art):
                    calls.append(request.url)
                    return artist if request.url.host == "utaitedb.net" else art

                lookup = utaite_artwork.ArtworkLookup(httpx.MockTransport(artifacts))
                for _ in range(2):
                    self.assertIsNone(
                        lookup.get(
                            utaite_artwork.approval_for(_MBID),
                            Path(tmp) / "metadata.db",
                        )
                    )
                self.assertEqual(len(calls), count)
                self.assertFalse(list(Path(tmp).iterdir()))

    def test_route_preserves_priority_checks_access_and_reuses_pinned_bytes(self):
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
            art = _PNG

            def upstream(request):
                calls.append(request)
                if request.url.host == "utaitedb.net":
                    self.assertEqual(request.url.path, "/api/artists/42")
                    self.assertEqual(request.url.params["fields"], "MainPicture")
                    response = httpx.Response(200, json=_artist())
                    response.headers["Set-Cookie"] = (
                        "fixture=private; Domain=utaitedb.net"
                    )
                    return response
                self.assertEqual(str(request.url), _PICTURE)
                return _image(art)

            async def access(request):
                token = request.headers.get("Authorization")
                if token not in {"Bearer listener", "Bearer outsider"}:
                    raise HTTPException(401)
                return {"id": token.removeprefix("Bearer ")}

            app = FastAPI()
            app.include_router(client_routes.router)
            detail = "/api/catalog/music/artists/local-artist?language=en"
            artwork = "/api/catalog/items/local-artist/images/Primary?language=en"
            source = artwork + "&source=utaitedb"
            approved = {"Authorization": "Bearer listener"}
            relation = {
                "type": "other databases",
                "url": {"resource": "https://utaitedb.net/Ar/42"},
            }
            with (
                patch.dict(os.environ, _env(_MANIFEST)),
                patch.object(
                    utaite_artwork,
                    "lookup",
                    utaite_artwork.ArtworkLookup(httpx.MockTransport(upstream)),
                ),
                patch.object(
                    MusicBrainzClient,
                    "_request",
                    side_effect=lambda *_: {
                        "id": _MBID,
                        "name": "MusicBrainz Name",
                        "relations": [relation],
                    },
                ) as musicbrainz,
                patch.object(MetadataLanguageSettings, "get", return_value=["en"]),
                patch.object(client_routes, "catalog", catalog),
                patch.object(
                    client_routes, "_require_image_access", side_effect=access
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
                self.assertEqual(client.get(source).status_code, 401)
                self.assertEqual(
                    client.get(
                        source, headers={"Authorization": "Bearer outsider"}
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    client.get(source + "&v=stale", headers=approved).status_code, 404
                )
                self.assertEqual(client.get(artwork, headers=approved).status_code, 202)
                self.assertEqual(calls, [])
                artist = client.get(detail).json()["artist"]
                self.assertEqual(artist["metadata"]["title"], "MusicBrainz Name")
                self.assertEqual(
                    artist["metadata"]["images"]["Primary"],
                    {
                        "provider": "utaitedb",
                        "url": source,
                        "sourceUrl": _PICTURE,
                        "credit": "Fixture Artist",
                    },
                )
                self.assertNotIn(_MANIFEST["permissionReference"], json.dumps(artist))
                self.assertEqual(artwork_descriptors([artist], "en"), [])
                artist["metadata"]["images"]["Primary"].pop("provider")
                self.assertEqual(artwork_descriptors([artist], "en"), [])

                response = client.get(
                    source + "&w=320&token=fixture",
                    headers={
                        **approved,
                        "Referer": "https://listener.example/",
                        "Cookie": "session=private",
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
                    self.assertNotIn("token", request.url.params)
                (saved,) = (path / "metadata-cache" / "images" / "utaitedb").iterdir()
                self.assertEqual(saved.read_bytes(), _PNG)
                self.assertEqual(saved.suffix, ".png")
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM metadata_images"), [(0,)]
                )

                # Fresh process and unavailable remote provider still use exactly the approved original.
                with patch.object(
                    utaite_artwork,
                    "lookup",
                    utaite_artwork.ArtworkLookup(httpx.MockTransport(upstream)),
                ):
                    self.assertEqual(
                        client.get(source + "&w=160", headers=approved).content, _PNG
                    )
                self.assertEqual(len(calls), 2)
                with patch.dict(os.environ, _env()):
                    self.assertEqual(
                        client.get(source, headers=approved).status_code, 404
                    )
                    self.assertNotIn(
                        "Primary",
                        client.get(detail).json()["artist"]["metadata"]["images"],
                    )
                self.assertEqual(len(calls), 2)
                self.assertTrue(saved.is_file())

                # Corrupted storage does not serve a different original or accept changed provider bytes.
                saved.write_bytes(_PNG + b"changed")
                art = _PNG + b"changed"
                with patch.object(
                    utaite_artwork,
                    "lookup",
                    utaite_artwork.ArtworkLookup(httpx.MockTransport(upstream)),
                ):
                    self.assertEqual(
                        client.get(source, headers=approved).status_code, 404
                    )
                self.assertEqual(len(calls), 4)
                self.assertEqual(saved.read_bytes(), _PNG + b"changed")

                local = path / "existing.webp"
                local.write_bytes(b"existing fixture artwork")
                for provider in ("local", "lastfm", "custom"):
                    db.execute(
                        "INSERT OR REPLACE INTO catalog_artwork_selection(entity_id,locale,image_type,provider,local_path,version,updated_at) "
                        "VALUES('local-artist','en','Primary',?,?,'existing','now')",
                        (provider, str(local)),
                    )
                    self.assertEqual(
                        client.get(source, headers=approved).content, local.read_bytes()
                    )
                self.assertEqual(len(calls), 4)
