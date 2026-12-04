import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import track_move_witness as witness
from app.database import DatabaseHandler


class TrackMoveWitnessTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db = DatabaseHandler("sqlite", {}, str(self.root / "index.db"))
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE libraries(id TEXT, directory TEXT)")
        self.db.execute("INSERT INTO libraries VALUES('music',?)", (str(self.root),))
        self.db.execute(
            "CREATE TABLE library_entities(id TEXT, library_id TEXT, entity_type TEXT)"
        )
        self.db.execute(
            "CREATE TABLE media_files(entity_id TEXT,id TEXT,relative_path TEXT,role TEXT,size INTEGER,modified_ns INTEGER,file_hash TEXT)"
        )
        self.db.execute(
            "CREATE TABLE user_item_state(entity_id TEXT,favorite INTEGER,position_seconds REAL,played INTEGER,play_count INTEGER)"
        )

    def index(self, name, relative, data=None):
        path = self.root / relative
        if data is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        info = path.stat()
        self.db.execute(
            "INSERT INTO library_entities VALUES(?,'music','track')", (name,)
        )
        self.db.execute(
            "INSERT INTO media_files VALUES(?,?,?,'media',?,?,NULL)",
            (name, name + "-file", relative, info.st_size, info.st_mtime_ns),
        )
        return self.observed(name)

    def observed(self, name):
        return witness.track_files(self.db, [name])[name][0]

    def mark(self, name):
        self.db.execute(
            "INSERT INTO user_item_state VALUES(?,1,1,0,0)",
            (name,),
        )

    def setup_move(self):
        original = self.index("old", "original/song.mp3", b"proof bytes")
        self.mark("old")
        witness._capture(self.db, "old")
        self.assertEqual(
            self.observed("old").witness,
            original.bind_digest(hashlib.sha256(b"proof bytes").hexdigest()),
        )
        (self.root / "original").rename(self.root / "new")
        path = self.root / "new/song.mp3"
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, original.modified_ns + 3_000_000_000))
        self.index("new", "new/song.mp3")

    def test_stat_change_moves_same_bytes_and_rechecks_live_binding(self):
        self.setup_move()
        moves, excluded = witness.find_track_moves(
            self.db, self.root, ["old"], ["new"], lambda: False
        )
        self.assertEqual(excluded, {"old", "new"})
        self.assertEqual(len(moves), 1)
        match = moves[0]
        self.assertEqual(
            (match.old.file_id, match.new.file_id), ("old-file", "new-file")
        )
        self.assertTrue(match.files_still_apply(self.root))
        with self.db.transaction() as cursor:
            self.assertTrue(match.binding_still_applies(cursor))
            cursor.execute(
                "UPDATE media_files SET relative_path='different' WHERE id='new-file'"
            )
            self.assertFalse(match.binding_still_applies(cursor))

    def test_equal_stat_replacement_cannot_match(self):
        row = self.index("old", "original/song.mp3", b"AAAA")
        self.mark("old")
        witness._capture(self.db, "old")
        (self.root / "original").rename(self.root / "new")
        path = self.root / "new/song.mp3"
        path.write_bytes(b"BBBB")
        os.utime(path, ns=(row.modified_ns, row.modified_ns))
        self.index("new", "new/song.mp3")
        moves, excluded = witness.find_track_moves(
            self.db, self.root, ["old"], ["new"], lambda: False
        )
        self.assertFalse(moves)
        self.assertEqual(excluded, {"old", "new"})

    def test_duplicate_or_incomplete_size_bucket_declines_the_entire_bucket(self):
        self.setup_move()
        self.index("duplicate", "duplicate/song.mp3", b"proof bytes")
        for limit in (1, 2):
            with (
                self.subTest(limit=limit),
                patch.object(witness, "MAX_RECONCILE_FILES", limit),
                patch.object(
                    witness, "read_witness", wraps=witness.read_witness
                ) as read,
            ):
                moves, excluded = witness.find_track_moves(
                    self.db, self.root, ["old"], ["new", "duplicate"], lambda: False
                )
            self.assertFalse(moves)
            self.assertEqual(excluded, {"old", "new", "duplicate"})
            self.assertEqual(read.call_count, 2 if limit == 2 else 0)

    def test_cancel_and_stale_witness_cannot_fall_back_to_stat_match(self):
        self.setup_move()
        for cancel in (True, False):
            if not cancel:
                self.db.execute(
                    "UPDATE media_files SET file_hash=? WHERE id='old-file'",
                    (witness.STALE_HASH,),
                )
            moves, excluded = witness.find_track_moves(
                self.db, self.root, ["old"], ["new"], lambda cancel=cancel: cancel
            )
            self.assertFalse(moves)
            self.assertEqual(excluded, {"old", "new"})

    def test_capture_checks_state_and_rejects_a_concurrent_row_rebind(self):
        self.index("old", "song.mp3", b"proof bytes")
        with patch.object(witness, "read_witness", wraps=witness.read_witness) as read:
            witness._capture(self.db, "old")
            read.assert_not_called()
        self.mark("old")
        read = witness.read_witness

        def change_binding(*args):
            result = read(*args)
            self.db.execute(
                "UPDATE media_files SET relative_path='new/song.mp3' WHERE id='old-file'"
            )
            return result

        with patch.object(witness, "read_witness", side_effect=change_binding):
            witness._capture(self.db, "old")
        self.assertIsNone(self.observed("old").witness)

    def test_sparse_track_is_hashed_exactly_but_oversized_track_is_not_opened(self):
        path = self.root / "sparse.mp3"
        with path.open("wb") as file:
            file.seek(4_096)
            file.write(b"X")
        row = self.index("sparse", "sparse.mp3")
        result = witness.read_witness(self.root, row)
        self.assertIsNotNone(result)
        self.assertEqual(
            result[0],
            hashlib.sha256(b"\0" * 4_096 + b"X").hexdigest(),
        )
        with path.open("r+b") as file:
            file.truncate(witness.MAX_TRACK_BYTES + 1)
        big = self.index("big", "sparse.mp3")
        with patch.object(witness, "_open") as opener:
            self.assertIsNone(witness.read_witness(self.root, big))
            opener.assert_not_called()

    def test_mid_file_cancellation_does_not_publish_partial_digest(self):
        row = self.index("old", "song.mp3", b"a" * 20)
        checks = iter((False, False, True))
        with patch.object(witness, "CHUNK_SIZE", 10):
            self.assertIsNone(
                witness.read_witness(self.root, row, lambda: next(checks))
            )

    def test_in_place_rewrite_restoring_mtime_is_not_recorded(self):
        path = self.root / "song.mp3"
        row = self.index("old", "song.mp3", b"a" * 20)
        calls = 0

        def write_later_chunk():
            nonlocal calls
            calls += 1
            if calls == 3:
                with path.open("r+b") as file:
                    file.seek(10)
                    file.write(b"b" * 10)
                os.utime(path, ns=(row.modified_ns, row.modified_ns))
            return False

        with patch.object(witness, "CHUNK_SIZE", 10):
            self.assertIsNone(witness.read_witness(self.root, row, write_later_chunk))
