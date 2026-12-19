import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from app.account_sync import field_revision
from app.artist_follow_repair import (
    REPAIR_BARRIER_FIELD,
    FollowRepairConflict,
    apply_artist_follow_repair,
    preview_artist_follow_repair,
)
from app.catalog import Catalog
from app.database import DatabaseHandler
from app.notifications import FollowService, NotificationService
from app.offline_sync import AccountSyncRequest, AccountSyncService
from app.playlists import PlaylistService

ROOT = Path(__file__).resolve().parents[2]
VIEWER = "viewer"
SOURCE = "left"
DESTINATION = "right"
SOURCE_MBID = "00000000-0000-4000-8000-000000000001"
DESTINATION_MBID = "00000000-0000-4000-8000-000000000002"
DATE = "2026-11-01T12:00:00+00:00"


class ArtistFollowRepairTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "orchestrator.db"
        migration = Config(str(ROOT / "alembic.ini"))
        migration.set_main_option("script_location", str(ROOT / "migrations"))
        migration.set_main_option("sqlalchemy.url", f"sqlite:///{self.path}")
        command.upgrade(migration, "head")
        self.db = DatabaseHandler("sqlite", {}, str(self.path))
        self.addCleanup(self.db.close)
        with patch(
            "app.catalog.Config", return_value=SimpleNamespace(database=self.db)
        ):
            self.catalog = Catalog()
        self.service = AccountSyncService(self.catalog)
        self.db.write_many(
            [
                (
                    "INSERT INTO users(id,username,password) VALUES(?,?,?)",
                    (VIEWER, VIEWER, ""),
                ),
                (
                    (
                        "INSERT INTO libraries(id,name,type,directory,created_at,updated_at) "
                        "VALUES('music','Music','music',?,?,?)"
                    ),
                    (temporary.name, DATE, DATE),
                ),
                ("INSERT INTO user_library_access VALUES(?,'music',?)", (VIEWER, DATE)),
            ]
        )
        for artist, mbid in ((SOURCE, SOURCE_MBID), (DESTINATION, DESTINATION_MBID)):
            self.seed_entity(artist, "artist", None)
            self.seed_membership(artist, mbid)
        self.db.execute(
            "INSERT INTO user_follow_targets VALUES('follow',?,'music','artist','musicbrainz',?,?,?,?)",
            (VIEWER, DESTINATION_MBID, SOURCE, DATE, DATE),
        )

    def seed_entity(self, identifier, kind, parent):
        self.db.execute(
            "INSERT INTO library_entities(id,library_id,entity_type,parent_id,relative_path,created_at,updated_at) "
            "VALUES(?,'music',?,?,?,?,?)",
            (identifier, kind, parent, identifier, DATE, DATE),
        )

    def seed_membership(self, artist, mbid):
        self.db.execute(
            "INSERT INTO entity_provider_ids VALUES(?,'musicbrainz','artist',?,1)",
            (artist, mbid),
        )

    def seed_album(self, artist, label):
        release = f"{label}-release"
        track = f"{label}-track"
        self.seed_entity(release, "release", artist)
        self.seed_entity(track, "track", release)
        self.db.execute(
            "INSERT INTO media_files(id,entity_id,relative_path,role,size,modified_ns) "
            "VALUES(?,?,'01.mp3','media',100,1)",
            (f"{track}-media", track),
        )
        return track

    def preview(self):
        with self.db.transaction() as cursor:
            return preview_artist_follow_repair(cursor, "follow")

    def apply(self, plan):
        with self.db.transaction() as cursor:
            apply_artist_follow_repair(cursor, plan)

    def follows(self, artist):
        return FollowService(self.db).following_for_entity(VIEWER, artist)

    def watchlist(self):
        return [
            i["id"]
            for i in PlaylistService(self.catalog).watchlist(VIEWER, "en")["items"]
        ]

    def revision(self, target, field="following"):
        return field_revision(self.db, VIEWER, target, field)["revision"]

    def sync(self, sequence, kind, target, revision, observed=None):
        instance = self.db.read_execute(
            "SELECT instance_id FROM offline_server WHERE id=1"
        )[0][0]
        operation = {
            "id": str(uuid4()),
            "sequence": sequence,
            "kind": kind,
            "targetId": target,
            "activityMs": int(time.time() * 1000) + sequence * 1000,
            "clockTrusted": True,
            "baseRevision": revision,
        }
        if observed is not None:
            operation["payload"] = {"observedArtistMusicBrainzId": observed}
        request = AccountSyncRequest(
            serverInstanceId=instance, deviceId="cell", operations=[operation]
        )
        return self.service.synchronize(VIEWER, request)["acknowledgements"][0]

    def snapshot(self):
        return (
            self.db.read_execute("SELECT * FROM user_follow_targets ORDER BY id"),
            self.db.read_execute(
                "SELECT * FROM account_sync_fields ORDER BY target_id,field"
            ),
        )

    def test_repair_rebinds_watchlist_and_preserves_intent_without_replaying_admissions(
        self,
    ):
        self.assertEqual(self.watchlist(), [SOURCE])
        self.assertTrue(self.follows(SOURCE))
        self.assertTrue(self.follows(DESTINATION))
        admissions = NotificationService(self.db)
        with patch("app.discord_webhooks.publish") as publish:
            historical = self.seed_album(SOURCE, "previous")
            self.assertEqual(admissions.record_admissions({historical}), 1)
            publish.reset_mock()
            plan = self.preview()
            self.apply(plan)
            publish.assert_not_called()
            self.assertEqual(admissions.record_admissions({historical}), 0)
            publish.assert_not_called()
            self.assertEqual(
                admissions.record_admissions({self.seed_album(SOURCE, "other")}), 0
            )
            self.assertEqual(
                admissions.record_admissions({self.seed_album(DESTINATION, "wanted")}),
                1,
            )
        self.assertFalse(self.follows(SOURCE))
        self.assertTrue(self.follows(DESTINATION))
        self.assertEqual(self.watchlist(), [DESTINATION])
        self.assertEqual(
            self.db.read_execute(
                "SELECT entity_id,created_at,provider_id FROM user_follow_targets"
            ),
            [(DESTINATION, DATE, DESTINATION_MBID)],
        )
        self.assertGreater(self.revision(SOURCE), plan.source_revision)
        self.assertGreater(self.revision(DESTINATION), plan.destination_revision)
        self.assertEqual(
            self.revision(SOURCE, REPAIR_BARRIER_FIELD), self.revision(SOURCE)
        )
        self.assertEqual(
            self.revision(DESTINATION, REPAIR_BARRIER_FIELD), self.revision(DESTINATION)
        )
        data = self.snapshot()
        with self.assertRaises(FollowRepairConflict):
            self.apply(plan)
        self.assertEqual(self.snapshot(), data)

    def test_terminal_guard_rejects_stale_or_absent_identity_even_with_trusted_clock(
        self,
    ):
        plan = self.preview()
        self.apply(plan)
        for sequence, kind, target, revision, observed in (
            (1, "follow", SOURCE, plan.source_revision, DESTINATION_MBID),
            (2, "unfollow", DESTINATION, plan.destination_revision, DESTINATION_MBID),
            (3, "follow", SOURCE, self.revision(SOURCE), None),
            (4, "follow", SOURCE, self.revision(SOURCE), DESTINATION_MBID),
            (5, "follow", SOURCE, plan.source_revision, SOURCE_MBID),
        ):
            with self.subTest(sequence=sequence):
                ack = self.sync(sequence, kind, target, revision, observed)
                self.assertEqual(ack["outcome"], "superseded")
                self.assertEqual(ack["state"]["following"], target == DESTINATION)
        self.assertEqual(self.watchlist(), [DESTINATION])
        source_rev = self.revision(SOURCE)
        ack = self.sync(6, "follow", SOURCE, source_rev, SOURCE_MBID)
        self.assertEqual(ack["outcome"], "applied")
        self.assertTrue(ack["state"]["following"])
        ack = self.sync(7, "unfollow", SOURCE, source_rev, None)
        self.assertEqual(ack["outcome"], "superseded")
        self.assertEqual(self.revision(SOURCE, REPAIR_BARRIER_FIELD), source_rev)
        unrelated = "unrelated"
        self.seed_entity(unrelated, "artist", None)
        self.assertEqual(self.sync(8, "follow", unrelated, 0)["outcome"], "applied")
        # The direct authenticated catalog path isn't an offline mutation.
        self.assertFalse(
            self.catalog.update_state(VIEWER, DESTINATION, {"following": False})[
                "following"
            ]
        )

    def test_refuses_stale_review_or_unsafe_candidate_without_writing(self):
        plan = self.preview()
        changes = (
            (
                "INSERT INTO account_sync_fields VALUES(?,'right','following',1,1,'server',NULL)",
                (VIEWER,),
                "DELETE FROM account_sync_fields WHERE target_id='right' AND field='following'",
                (),
            ),
            (
                "DELETE FROM user_library_access",
                (),
                "INSERT INTO user_library_access VALUES(?,'music',?)",
                (VIEWER, DATE),
            ),
            (
                "UPDATE user_follow_targets SET provider='entity'",
                (),
                "UPDATE user_follow_targets SET provider='musicbrainz'",
                (),
            ),
            (
                "UPDATE entity_provider_ids SET provider_id=? WHERE entity_id='right'",
                (SOURCE_MBID,),
                "UPDATE entity_provider_ids SET provider_id=? WHERE entity_id='right'",
                (DESTINATION_MBID,),
            ),
        )
        for sql, params, undo, undo_params in changes:
            with self.subTest(mutation=sql):
                self.db.execute(sql, params)
                data = self.snapshot()
                with self.assertRaises(FollowRepairConflict):
                    self.apply(plan)
                self.assertEqual(self.snapshot(), data)
                self.db.execute(undo, undo_params)
        self.seed_entity("ambiguous", "artist", None)
        self.seed_membership("ambiguous", DESTINATION_MBID)
        data = self.snapshot()
        with self.assertRaisesRegex(FollowRepairConflict, "no unique"):
            self.preview()
        self.assertEqual(self.snapshot(), data)

    def test_cli_preview_is_read_only_and_applies_only_the_reviewed_row(self):
        tool = ROOT / "orchestrator/scripts/repair_artist_follow.py"
        plan_file = self.path.parent / "review.json"

        def run(*args):
            return subprocess.run(
                [sys.executable, str(tool), "--database", str(self.path), *args],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )

        data = self.snapshot()
        preview = run("--preview", "follow")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(
            json.loads(preview.stdout)["destination_artist_id"], DESTINATION
        )
        self.assertEqual(self.snapshot(), data)
        plan_file.write_text(preview.stdout, encoding="utf-8")
        apply = run("--apply-reviewed", str(plan_file))
        self.assertEqual(apply.returncode, 0, apply.stderr)
        self.assertEqual(self.watchlist(), [DESTINATION])
        data = self.snapshot()
        repeat = run("--apply-reviewed", str(plan_file))
        self.assertNotEqual(repeat.returncode, 0)
        self.assertEqual(self.snapshot(), data)
