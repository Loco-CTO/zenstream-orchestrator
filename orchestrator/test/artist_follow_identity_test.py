import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from app.catalog import Catalog
from app.database import DatabaseHandler
from app.metadata_services import CATALOG_ITEM_PROJECTION_SCHEMA
from app.notifications import FollowService
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
DATE = "2026-11-01T12:00:00+00:00"
MBID = "00000000-0000-4000-8000-000000000001"
OTHER_MBID = "00000000-0000-4000-8000-000000000002"


class ArtistFollowIdentityTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "orchestrator.db"
        migration = Config(str(ROOT / "alembic.ini"))
        migration.set_main_option("script_location", str(ROOT / "migrations"))
        migration.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
        command.upgrade(migration, "head")
        self.db = DatabaseHandler("sqlite", {}, str(path))
        self.addCleanup(self.db.close)
        cfg = SimpleNamespace(database=self.db)
        self.enterContext(patch("app.models.metadata.Config", return_value=cfg))
        with patch("app.catalog.Config", return_value=cfg):
            self.catalog = Catalog()
        for user in ("viewer", "other"):
            self.db.execute(
                "INSERT INTO users(id,username,password) VALUES(?,?,?)",
                (user, user, ""),
            )
        for library in ("music", "second"):
            self.db.execute(
                "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
                "VALUES(?,?,'music',?,?,?)",
                (library, library, f"{temporary.name}/{library}", DATE, DATE),
            )
        for user in ("viewer", "other"):
            self.db.execute(
                "INSERT INTO user_library_access VALUES(?,'music',?)", (user, DATE)
            )

    def seed(self, identifier, mbid=None, *, kind="artist", library="music"):
        self.db.execute(
            "INSERT INTO library_entities(id,library_id,entity_type,relative_path,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (identifier, library, kind, identifier, DATE, DATE),
        )
        if mbid:
            self.db.execute(
                "INSERT INTO entity_provider_ids VALUES(?,'musicbrainz','artist',?,1)",
                (identifier, mbid),
            )

    def item(self, entity_id, user="viewer"):
        return self.catalog.item(user, entity_id, "en")

    def test_artist_observation_is_unique_grant_scoped_and_account_specific(self):
        self.seed("one", MBID)
        self.seed("copy", MBID, library="second")
        self.seed("local")
        self.seed("invalid", "invalid-id")
        self.seed("not-artist", MBID, kind="track")
        FollowService(self.db).set_for_entity("viewer", "one", True)
        observed = {"musicBrainzId": MBID, "followingRevision": 1}
        self.assertEqual(self.item("one")["artistFollowIdentity"], observed)
        self.assertEqual(
            self.catalog.music_artist_detail("viewer", "one", "en")["artist"][
                "artistFollowIdentity"
            ],
            observed,
        )
        self.assertEqual(
            self.item("one", "other")["artistFollowIdentity"],
            {"musicBrainzId": MBID, "followingRevision": 0},
        )
        for name in ("local", "invalid", "not-artist"):
            self.assertNotIn("artistFollowIdentity", self.item(name))
        with self.assertRaises(HTTPException) as error:
            self.item("copy")
        self.assertEqual(error.exception.status_code, 404)
        self.seed("ambiguous", MBID)
        for name in ("one", "ambiguous"):
            self.assertNotIn("artistFollowIdentity", self.item(name))

    def test_stale_cache_identity_is_never_inferred_or_used_for_a_new_observation(self):
        self.seed("one", MBID)
        self.seed("local")
        projection = json.dumps(
            {
                "title": "Stale artist display",
                "ids": [
                    {
                        "provider": "musicbrainz",
                        "identifierType": "artist",
                        "id": OTHER_MBID,
                    }
                ],
                "images": {},
                "_catalogItemProjectionSchema": CATALOG_ITEM_PROJECTION_SCHEMA,
            }
        )
        for name in ("one", "local"):
            self.db.execute(
                "INSERT INTO catalog_metadata_projection(entity_id,locale,payload,updated_at) "
                "VALUES(?,'en',?,?)",
                (name, projection, DATE),
            )
            item = self.item(name)
            self.assertEqual(item["metadata"]["ids"][0]["id"], OTHER_MBID)
            self.assertNotIn("artistFollowIdentity", item)
        self.db.execute("DELETE FROM catalog_metadata_projection WHERE entity_id='one'")
        self.assertEqual(
            self.item("one")["artistFollowIdentity"]["musicBrainzId"], MBID
        )

    def test_batch_hydration_does_not_query_identity_per_artist(self):
        names = [f"artist-{index}" for index in range(8)]
        for index, name in enumerate(names, 1):
            self.seed(name, f"00000000-0000-4000-8000-{index:012d}")
        with patch.object(
            self.catalog.db, "execute", wraps=self.catalog.db.execute
        ) as execute:
            rows = self.catalog.items_by_ids("viewer", names, "en")
        self.assertEqual([row["id"] for row in rows], names)
        self.assertTrue(all("artistFollowIdentity" in row for row in rows))
        observed_queries = [
            call.args[0]
            for call in execute.call_args_list
            if "sync.field='following'" in call.args[0]
        ]
        self.assertEqual(len(observed_queries), 1)
