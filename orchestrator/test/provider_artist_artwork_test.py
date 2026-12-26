import base64
import hashlib
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import httpx
from alembic import command
from alembic.config import Config as AlembicConfig
from api.zenstream import client_routes, library_routes
from app import deezer_artwork, utaite_artwork, utaite_metadata
from app.catalog import Catalog
from app.client_auth import CLIENT_SESSION_COOKIE
from app.database import DatabaseHandler
from app.metadata_plugins import permitted, set_enabled
from app.metadata_services import MetadataIngestService
from app.models.admin import Admin
from app.models.metadata import MetadataCache, MetadataLanguageSettings
from app.offline_bundle import artwork_descriptors
from app.providers import MetadataService, MusicBrainzClient
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

_MBID = "425ea6b5-766d-4fe6-baf5-fd14cda7bceb"
_OTHER_MBID = "aea6ccea-deb0-44bb-886e-d91aa4c358bf"
_DEEZER_PROFILE = "https://www.deezer.com/en/artist/42"
_DEEZER_IMAGE = (
    "https://cdn-images.dzcdn.net/images/artist/" + "a" * 32 + "/250x250-80.png"
)
_UTAITE_PROFILE = "https://utaitedb.net/Ar/52"
_UTAITE_IMAGE = "https://static.utaitedb.net/Artist/52.png"
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jSJkAAAAASUVORK5CYII="
)
_VERSION = f"artist-{hashlib.sha256(_PNG).hexdigest()}"
_IMAGE = "/api/catalog/items/local-artist/images/Primary?language=en"
_DETAIL = "/api/catalog/music/artists/local-artist?language=en"
_SETTINGS = "/api/admin/metadata/artist-artwork"
_ORIGIN = "https://testserver"
_OFF = {"deezer": False, "utaitedb": False}


def _mb_links(*links, artist_id=_MBID, ended=False):
    return {
        "id": artist_id,
        "name": "MusicBrainz Name",
        "relations": [
            {"type": kind, "url": {"resource": url}, "ended": ended}
            for kind, url in links
        ],
    }


class ProviderArtistArtworkTest(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.path = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.dbpath = self.path / "metadata.db"
        project = Path(__file__).resolve().parents[2]
        config = AlembicConfig(str(project / "alembic.ini"))
        config.set_main_option("script_location", str(project / "migrations"))
        config.set_main_option("sqlalchemy.url", f"sqlite:///{self.dbpath}")
        command.upgrade(config, "head")
        self.db = DatabaseHandler("sqlite", {}, str(self.dbpath))
        self.stack.callback(self.db.close)
        self.db.execute(
            "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
            "VALUES('music','Music','music',?,'now','now')",
            (str(self.path),),
        )
        self.db.execute(
            "INSERT INTO library_entities(id,library_id,entity_type,relative_path,created_at,updated_at) "
            "VALUES('local-artist','music','artist','Tagged Name','now','now')"
        )
        self.db.execute(
            "INSERT INTO entity_provider_ids(entity_id,provider,identifier_type,provider_id,is_primary) "
            "VALUES('local-artist','musicbrainz','artist',?,1)",
            (_MBID,),
        )
        self.cache = MetadataCache.__new__(MetadataCache)
        self.cache.db = self.db
        service = MetadataService()
        service.cache = self.cache
        self.ingest = MetadataIngestService(service, background_assets=False)
        catalog = Catalog.__new__(Catalog)
        catalog.db = self.db
        catalog.allowed_libraries = lambda user: (
            {"music"} if user == "listener" else set()
        )
        catalog._read_model_ready = lambda: True
        self.catalog = catalog
        self.calls = []
        self.links = _mb_links(
            ("free streaming", _DEEZER_PROFILE), ("other databases", _UTAITE_PROFILE)
        )

        # Use the actual Admin database/login and router authentication boundary.
        for target in (
            "app.models.admin.Config",
            "app.models.account.Config",
            "app.config.Config",
        ):
            self.stack.enter_context(patch(target)).return_value.database = self.db
        root = Admin("fixture-root")
        self.db.execute(
            "INSERT INTO users(id,username,password,password_scheme,role) "
            "VALUES('fixture-root','fixture-root',?,'argon2id','root')",
            (root.hash_password("fixture-password"),),
        )
        self.token = root.login("fixture-password")
        self.assertIsInstance(self.token, str)
        self.musicbrainz = self.stack.enter_context(
            patch.object(
                MusicBrainzClient, "_request", side_effect=lambda *_: self.links
            )
        )
        self.stack.enter_context(
            patch.object(MetadataLanguageSettings, "get", return_value=["en"])
        )
        self.stack.enter_context(patch.object(client_routes, "catalog", catalog))
        self.stack.enter_context(
            patch.object(
                client_routes,
                "_require_account",
                return_value=({"id": "listener"}, None),
            )
        )
        self.stack.enter_context(
            patch.object(client_routes, "_require_access", side_effect=self._access)
        )
        self.utaite_text = self.stack.enter_context(
            patch.object(utaite_metadata.artist_lookup, "get", return_value=None)
        )

        app = FastAPI()
        app.include_router(library_routes.router)
        app.include_router(client_routes.router)
        self.client = self.stack.enter_context(TestClient(app, base_url=_ORIGIN))
        self.client.cookies.set(CLIENT_SESSION_COOKIE, self.token)
        self.approved = {"Authorization": "Bearer listener"}
        self._providers(self.stack)

    @staticmethod
    async def _access(request, kind="resource", **claims):
        token = request.headers.get("Authorization")
        if (
            kind == "artwork"
            and request.query_params.get("access_token") == "fixture-ticket"
        ):
            return {"id": "listener"}
        if token not in {"Bearer listener", "Bearer outsider"}:
            raise HTTPException(401)
        return {"id": token.removeprefix("Bearer ")}

    def _providers(self, stack, responder=None):
        for module, cls in (
            (deezer_artwork, deezer_artwork.DeezerArtwork),
            (utaite_artwork, utaite_artwork.UtaiteArtwork),
        ):
            stack.enter_context(
                patch.object(
                    module,
                    "lookup",
                    cls(httpx.MockTransport(responder or self._vendor)),
                )
            )

    def _vendor(self, request):
        self.calls.append(request)
        if request.url.host == "api.deezer.com":
            self.assertEqual(request.url.path, "/artist/42")
            response = httpx.Response(
                200, json={"id": 42, "picture_medium": _DEEZER_IMAGE}
            )
        elif request.url.host == "utaitedb.net":
            self.assertEqual(request.url.path, "/api/artists/52")
            self.assertEqual(request.url.params["fields"], "MainPicture")
            response = httpx.Response(
                200,
                json={
                    "id": 52,
                    "mainPicture": {"urlOriginal": _UTAITE_IMAGE, "mime": "image/png"},
                },
            )
        else:
            self.assertIn(str(request.url), {_DEEZER_IMAGE, _UTAITE_IMAGE})
            return httpx.Response(
                200, content=_PNG, headers={"Content-Type": "image/png"}
            )
        response.headers["Set-Cookie"] = "fixture=private"
        return response

    def _save(self, **settings):
        for provider, enabled in {**_OFF, **settings}.items():
            result = self.client.put(
                "/api/admin/metadata/providers/" + provider,
                json={"enabled": enabled},
                headers={"Origin": _ORIGIN},
            )
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["enabled"], enabled)
        return self.client.get(_SETTINGS).json()

    def _refresh(self):
        self.ingest.ingest_locales("musicbrainz", "artist", _MBID, ["en"], force=True)

    def _art(self):
        response = self.client.get(_DETAIL)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["artist"]

    def test_settings_default_off_ignore_old_env_and_require_same_origin_admin(self):
        with patch.dict(
            os.environ,
            {
                "ZENSTREAM_DEEZER_ARTWORK_AUTHORIZED": "1",
                "ZENSTREAM_DEEZER_ARTWORK_STORAGE_AUTHORIZED": "1",
                "ZENSTREAM_UTAITE_ARTWORK_APPROVALS": "legacy-not-read",
            },
        ):
            self.assertEqual(self.client.get(_SETTINGS).json(), _OFF)
            self._refresh()
            self.assertEqual(self.musicbrainz.call_args.args[1]["inc"], "aliases+tags")
            self.assertEqual(self._art()["metadata"]["images"], {})
            self.assertEqual(
                self.client.get(_IMAGE, headers=self.approved).status_code, 202
            )
            self.assertEqual(
                self.client.get(
                    _IMAGE + "&source=deezer", headers=self.approved
                ).status_code,
                202,
            )
            self.assertEqual(self.calls, [])
        for values in (
            {},
            [],
            {"deezer": 1},
            {"deezer": "true"},
            {"utaitedb": None},
            {**_OFF, "extra": True},
        ):
            self.assertEqual(
                self.client.patch(
                    _SETTINGS, json=values, headers={"Origin": _ORIGIN}
                ).status_code,
                400,
            )
        self.assertEqual(
            self.client.patch(
                _SETTINGS,
                json={"deezer": True, "utaitedb": True},
                headers={"Origin": "https://elsewhere.invalid"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                _SETTINGS, json={**_OFF, "deezer": True}, headers={"Origin": _ORIGIN}
            ).status_code,
            405,
        )
        self.assertEqual(self.client.get(_SETTINGS).json(), _OFF)
        self.client.cookies.clear()
        self.assertEqual(
            self.client.get(
                _SETTINGS, headers={"Authorization": f"Bearer {self.token}"}
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.patch(
                _SETTINGS,
                json={**_OFF, "deezer": True},
                headers={"Origin": _ORIGIN, **self.approved},
            ).status_code,
            401,
        )
        self.assertEqual({name: permitted(name, self.db) for name in _OFF}, _OFF)

    def test_legacy_artwork_endpoint_cannot_enable_utaite_text(self):
        headers = {"Origin": _ORIGIN}
        blocked = self.client.patch(
            _SETTINGS, json={"utaitedb": True, "deezer": True}, headers=headers
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(self.client.get(_SETTINGS).json(), _OFF)
        self._save(utaitedb=True)
        self.assertEqual(
            self.client.patch(_SETTINGS, json={"deezer": True}, headers=headers).json(),
            {"deezer": True, "utaitedb": True},
        )
        self.assertEqual(
            self.client.patch(
                _SETTINGS, json={"utaitedb": False}, headers=headers
            ).json(),
            {"deezer": True, "utaitedb": False},
        )

    def test_partial_saves_are_atomic_across_sqlite_connections(self):
        other = DatabaseHandler("sqlite", {}, str(self.dbpath))
        self.addCleanup(other.close)
        with ThreadPoolExecutor(max_workers=2) as pool:
            for _ in range(6):
                set_enabled("deezer", True, self.db)
                set_enabled("utaitedb", False, self.db)
                barrier = Barrier(2, timeout=5)

                def update(db, provider, enabled, barrier=barrier):
                    barrier.wait()
                    set_enabled(provider, enabled, db)

                disable = pool.submit(update, self.db, "deezer", False)
                enable = pool.submit(update, other, "utaitedb", True)
                disable.result(timeout=5)
                enable.result(timeout=5)
                expected = {"deezer": False, "utaitedb": True}
                for db in (self.db, other):
                    self.assertEqual(
                        {name: permitted(name, db) for name in _OFF}, expected
                    )

    def test_both_providers_persist_and_serve_marker_free_versioned_images(self):
        for provider, artist_id in (("deezer", 42), ("utaitedb", 52)):
            with self.subTest(provider=provider):
                self.assertEqual(
                    self._save(**{provider: True}), {**_OFF, provider: True}
                )
                reopened = DatabaseHandler("sqlite", {}, str(self.dbpath))
                self.assertTrue(permitted(provider, reopened))
                reopened.close()
                self._refresh()
                if provider == "utaitedb":
                    self.utaite_text.assert_called_once_with(artist_id)
                else:
                    self.utaite_text.assert_not_called()
                self.assertEqual(
                    self.musicbrainz.call_args.args[1]["inc"], "aliases+tags+url-rels"
                )
                self.assertEqual(self.calls, [])
                self.assertEqual(self.client.get(_IMAGE).status_code, 401)
                self.assertEqual(
                    self.client.get(
                        _IMAGE, headers={"Authorization": "Bearer outsider"}
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    self.client.get(
                        f"{_IMAGE}&v={_VERSION}", headers=self.approved
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    self._art()["metadata"]["images"]["Primary"],
                    {"provider": provider, "url": _IMAGE},
                )
                self.assertEqual(self.calls, [])

                cold = self.client.get(
                    _IMAGE + "&w=320&access_token=fixture-ticket",
                    headers={
                        "Referer": "https://viewer.invalid",
                        "Cookie": "fixture=secret",
                    },
                )
                self.assertEqual(cold.status_code, 200, cold.text)
                self.assertEqual(cold.content, _PNG)
                self.assertEqual(cold.headers["cache-control"], "private, max-age=300")
                self.assertEqual(cold.headers["etag"], f'"{_VERSION}"')
                self.assertEqual(cold.headers["content-type"], "image/png")
                self.assertEqual(cold.headers["x-content-type-options"], "nosniff")
                self.assertEqual(len(self.calls), 2)
                for request in self.calls:
                    self.assertTrue(
                        {"authorization", "referer", "cookie"}.isdisjoint(
                            request.headers
                        )
                    )
                    self.assertNotIn("access_token", request.url.params)
                (saved,) = (
                    self.path / "metadata-cache" / "images" / provider / str(artist_id)
                ).iterdir()
                self.assertEqual(saved.read_bytes(), _PNG)
                self.assertEqual(saved.name, f"{_VERSION}.png")

                artist = self._art()
                self.assertEqual(artist["metadata"]["title"], "MusicBrainz Name")
                url = artist["metadata"]["images"]["Primary"]["url"]
                self.assertEqual(url, f"{_IMAGE}&v={_VERSION}")
                self.assertEqual(artwork_descriptors([artist], "en"), [])
                artist["metadata"]["images"]["Primary"].pop("provider")
                self.assertEqual(artwork_descriptors([artist], "en"), [])
                with ExitStack() as new_process:
                    self._providers(
                        new_process,
                        lambda _: self.fail("warm read made a provider request"),
                    )
                    warm = self.client.get(url + "&w=160", headers=self.approved)
                    self.assertEqual(warm.content, _PNG)
                    self.assertEqual(
                        warm.headers["cache-control"],
                        "private, max-age=31536000, immutable",
                    )
                    self.assertEqual(
                        self.client.get(
                            url.replace(_VERSION, "artist-" + "0" * 64),
                            headers=self.approved,
                        ).status_code,
                        404,
                    )
                    self._save()
                    self.assertNotIn("Primary", self._art()["metadata"]["images"])
                    self.assertEqual(
                        self.client.get(url, headers=self.approved).status_code, 404
                    )
                    self.assertEqual(
                        self.client.get(_IMAGE, headers=self.approved).status_code, 202
                    )
                self.assertTrue(saved.exists())
                self.calls.clear()

    def test_disabling_a_portrait_provider_stops_the_image_request(self):
        for provider, artist_id, lookup in (
            ("deezer", 42, deezer_artwork.DeezerArtwork),
            ("utaitedb", 52, utaite_artwork.UtaiteArtwork),
        ):
            with self.subTest(provider=provider):
                self._save(**{provider: True})

                def respond(request, provider=provider):
                    self.assertIn(request.url.host, {"api.deezer.com", "utaitedb.net"})
                    set_enabled(provider, False, self.db)
                    return self._vendor(request)

                self.calls.clear()
                self.assertIsNone(
                    lookup(httpx.MockTransport(respond)).get(artist_id, self.db)
                )
                self.assertEqual(len(self.calls), 1)

    def test_existing_art_and_identity_conflicts_never_fetch_provider(self):
        self._save(deezer=True, utaitedb=True)
        self._refresh()
        self.assertEqual(
            self.musicbrainz.call_args.args[1]["inc"], "aliases+tags+url-rels"
        )
        self.assertEqual(
            self.catalog.artist_artwork_references("listener", "local-artist"),
            [("utaitedb", 52), ("deezer", 42)],
        )
        self.cache.put(
            "musicbrainz",
            "artist",
            _OTHER_MBID,
            "",
            {
                deezer_artwork.RELATION_ID_FIELD: 42,
                utaite_artwork.RELATION_ID_FIELD: 52,
            },
        )
        self.assertEqual(
            self.catalog.artist_artwork_references("listener", "local-artist"), []
        )
        self.assertEqual(
            self.client.get(_IMAGE, headers=self.approved).status_code, 202
        )
        self.db.execute(
            "DELETE FROM metadata_cache WHERE provider_id=?", (_OTHER_MBID,)
        )
        self.db.execute(
            "UPDATE metadata_cache SET expires_at='2000-01-01T00:00:00Z' WHERE provider_id=?",
            (_MBID,),
        )
        self.assertEqual(
            self.client.get(_IMAGE, headers=self.approved).status_code, 202
        )
        self._refresh()
        local = self.path / "existing.webp"
        local.write_bytes(b"regular cached artwork")
        for provider in ("local", "lastfm", "custom"):
            self.db.execute(
                "INSERT OR REPLACE INTO catalog_artwork_selection(entity_id,locale,image_type,provider,local_path,version,updated_at) "
                "VALUES('local-artist','en','Primary',?,?,'existing','now')",
                (provider, str(local)),
            )
            self.assertEqual(
                self.client.get(_IMAGE, headers=self.approved).content,
                local.read_bytes(),
            )
            self.assertEqual(
                self.client.get(
                    f"{_IMAGE}&v={_VERSION}", headers=self.approved
                ).status_code,
                404,
            )
        self.assertEqual(self.calls, [])

    def test_only_active_exact_artist_relations_and_supported_origins(self):
        for module, verifier, kind, url, other in (
            (
                deezer_artwork,
                deezer_artwork.linked_artist_id,
                "free streaming",
                _DEEZER_PROFILE,
                "https://www.deezer.com/artist/43",
            ),
            (
                utaite_artwork,
                utaite_metadata.linked_artist_id,
                "other databases",
                _UTAITE_PROFILE,
                "https://utaitedb.net/Ar/53",
            ),
        ):
            self.assertTrue(verifier(_mb_links((kind, url)), _MBID))
            for payload in (
                _mb_links(("incorrect", url)),
                _mb_links((kind, url), artist_id=_OTHER_MBID),
                _mb_links((kind, url), ended=True),
                _mb_links((kind, url), (kind, other)),
            ):
                with self.subTest(module=module.NAME, payload=payload):
                    self.assertIsNone(verifier(payload, _MBID))

    def test_provider_failure_does_not_save_or_change_an_existing_version(self):
        self._save(deezer=True, utaitedb=True)
        self._refresh()
        cases = (
            (lambda: httpx.Response(200, json={"id": 666}), None, 2),
            (
                lambda: httpx.Response(
                    200,
                    json={
                        "id": 52,
                        "mergedTo": 99,
                        "mainPicture": {
                            "urlOriginal": _UTAITE_IMAGE,
                            "mime": "image/png",
                        },
                    },
                ),
                None,
                2,
            ),
            (
                lambda: httpx.Response(
                    302, headers={"Location": "https://bad.invalid"}
                ),
                None,
                2,
            ),
            (lambda: httpx.Response(429, headers={"Retry-After": "300"}), None, 2),
            (
                lambda: None,
                lambda: httpx.Response(
                    302, headers={"Location": "https://bad.invalid"}
                ),
                4,
            ),
            (
                lambda: None,
                lambda: httpx.Response(
                    200,
                    content=b"x" * (2 * 1024 * 1024 + 1),
                    headers={"Content-Type": "image/png"},
                ),
                4,
            ),
            (lambda: None, lambda: httpx.Response(200, text="not an image"), 4),
        )
        for document, image, calls in cases:

            def reply(request, document=document, image=image):
                if request.url.host in {"api.deezer.com", "utaitedb.net"}:
                    response = document()
                else:
                    response = image()
                if response is None:
                    return self._vendor(request)
                self.calls.append(request)
                return response

            with self.subTest(calls=calls), ExitStack() as stack:
                self._providers(stack, reply)
                self.assertEqual(
                    self.client.get(_IMAGE, headers=self.approved).status_code, 202
                )
                self.assertEqual(
                    self.client.get(_IMAGE, headers=self.approved).status_code, 202
                )
                self.assertEqual(len(self.calls), calls)
                self.calls.clear()
                self.assertFalse((self.path / "metadata-cache" / "images").exists())
