import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.database import DatabaseHandler
from app.models.playback_settings import PlaybackSettings
from app.playback import PlaybackManager
from fastapi import HTTPException


class _Process:
    def __init__(self, pid):
        self.pid = pid
        self.returncode = None
        self.stderr = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        assert self.returncode is not None
        return self.returncode

    def terminate(self):
        self.returncode = -15


class PlaybackWorkerCapacityTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = DatabaseHandler("sqlite", {}, str(self.root / "catalog.db"))
        stack.callback(self.db.close)
        self.db.execute(
            "CREATE TABLE playback_sessions(id TEXT PRIMARY KEY,user_id TEXT,entity_id TEXT,"
            "source_id TEXT,mode TEXT,state TEXT,output_directory TEXT,created_at TEXT,"
            "expires_at TEXT,process_id INTEGER,requested_start_seconds REAL,"
            "actual_start_seconds REAL,audio_stream_id TEXT,last_accessed_at TEXT,"
            "seek_generation INTEGER,completed_at TEXT,failure_code TEXT,failure_detail TEXT)"
        )
        self.db.execute(
            "CREATE TABLE playback_settings(id INTEGER PRIMARY KEY,max_transcodes INTEGER,"
            "max_transcodes_per_user INTEGER,trickplay_frame_width INTEGER,"
            "trickplay_frame_height INTEGER,trickplay_interval_seconds INTEGER,"
            "trickplay_workers INTEGER,trickplay_ffmpeg_threads INTEGER)"
        )
        self.db.execute("INSERT INTO playback_settings VALUES(1,0,0,320,180,10,1,4)")
        runtime = type(
            "FixturePlaybackManager",
            (PlaybackManager,),
            {
                name: {}
                for name in (
                    "_processes",
                    "_users",
                    "_session_keys",
                    "_seek_generations",
                    "_session_specs",
                    "_session_workers",
                    "_session_locks",
                )
            }
            | {"_lock": threading.RLock()},
        )
        self.manager = object.__new__(runtime)
        self.manager.db = self.db
        self.manager._file_path = MagicMock(return_value=("file", self.root / "media"))
        self.manager._watch = MagicMock()
        self.manager._monitor_startup = MagicMock()
        self.manager._monitor_idle = MagicMock()
        self.processes = []
        self.peak = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.hold_spawn = False
        for target, patch_args in (
            ("ffmpeg_path", {"return_value": "fixture-ffmpeg"}),
            ("transcode_directory", {"return_value": self.root / "transcodes"}),
            ("PlaybackSettings", {"return_value": PlaybackSettings(self.db)}),
            ("subprocess.Popen", {"side_effect": self._spawn}),
        ):
            stack.enter_context(patch(f"app.playback.{target}", **patch_args))

    def _spawn(self, command, **_options):
        if self.hold_spawn:
            self.started.set()
            self.assertTrue(self.release.wait(5))
        index = int(command[command.index("-start_number") + 1])
        playlist = Path(command[-1])
        filename = f"segment-{index:06d}.ts"
        (playlist.parent / filename).write_bytes(f"segment {index}".encode())
        playlist.write_text(f"#EXTM3U\n{filename}\n", encoding="utf-8")
        process = _Process(len(self.processes) + 100)
        self.processes.append(process)
        self.peak = max(self.peak, sum(p.poll() is None for p in self.processes))
        return process

    def _limits(self, global_limit, user_limit):
        self.db.execute(
            "UPDATE playback_settings SET max_transcodes=?,max_transcodes_per_user=?",
            (global_limit, user_limit),
        )

    def _start(self, user_id, entity_id):
        return self.manager._transcode(
            user_id,
            entity_id,
            {
                "id": "source-" + entity_id,
                "container": "mp4",
                "durationSeconds": 100,
                "videoCodec": "h264",
                "audioCodec": "aac",
            },
            "fixture-access",
            {"forceTranscoding": True},
        )["sessionId"]

    def _finish(self, user_id, session_id):
        worker = self.manager._session_workers[session_id]
        worker["process"].returncode = 0
        PlaybackManager._watch(
            self.manager, user_id, session_id, worker["process"], worker["generation"]
        )

    def _segment(self, user_id, session_id, index):
        return self.manager.session_file(
            user_id, session_id, f"segment-{index:06d}.ts"
        ).read_bytes()

    def test_retained_session_respects_global_limit_while_another_user_starts(self):
        self._limits(1, 0)
        retained = self._start("alice", "complete")
        self._finish("alice", retained)
        self.hold_spawn = True
        with ThreadPoolExecutor(max_workers=2) as executor:
            fresh = executor.submit(self._start, "bob", "new")
            try:
                self.assertTrue(self.started.wait(2))
                seek = executor.submit(self._segment, "alice", retained, 10)
            finally:
                self.release.set()
            live = fresh.result(timeout=3)
            with self.assertRaises(HTTPException) as rejected:
                seek.result(timeout=3)
        self.hold_spawn = False
        self.assertEqual(self.peak, 1)
        self.assertEqual(rejected.exception.status_code, 503)
        self.assertEqual(rejected.exception.headers["Retry-After"], "5")
        self.assertEqual(
            rejected.exception.detail["errorCode"], "TRANSCODE_LIMIT_REACHED"
        )
        self.assertEqual(rejected.exception.detail["sessionId"], retained)
        self.assertEqual(self._segment("alice", retained, 0), b"segment 0")
        self.assertEqual(self._segment("bob", live, 0), b"segment 0")
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM playback_sessions WHERE id=?", (retained,)
            ),
            [("completed",)],
        )
        self._finish("bob", live)
        self.assertEqual(self._segment("alice", retained, 10), b"segment 10")
        self.assertEqual(self.peak, 1)

    def test_per_user_limit_does_not_block_other_users_or_change_negotiate_error(self):
        self._limits(0, 1)
        retained = self._start("alice", "complete")
        # Exercise the gap before the watcher removes an exited process.
        self.manager._processes[retained].returncode = 0
        self._start("alice", "new")
        self._start("bob", "another")
        with self.assertRaises(HTTPException) as start_rejected:
            self._start("alice", "third")
        self.assertEqual(start_rejected.exception.status_code, 429)
        self.assertEqual(start_rejected.exception.headers["Retry-After"], "5")
        self.assertEqual(
            start_rejected.exception.detail["code"], "TRANSCODE_LIMIT_REACHED"
        )
        with self.assertRaises(HTTPException) as seek_rejected:
            self._segment("alice", retained, 10)
        self.assertEqual(seek_rejected.exception.status_code, 503)
        self.assertEqual(
            seek_rejected.exception.detail["errorCode"], "TRANSCODE_LIMIT_REACHED"
        )
        self.assertEqual(self.peak, 2)

    def test_live_seek_replaces_own_worker_at_limit_one(self):
        self._limits(1, 1)
        session_id = self._start("alice", "live")
        self.assertEqual(self._segment("alice", session_id, 0), b"segment 0")
        original = self.manager._processes[session_id]
        self.assertEqual(self._start("alice", "live"), session_id)
        self.assertEqual(self._segment("alice", session_id, 10), b"segment 10")
        self.assertIsNotNone(original.poll())
        self.assertIsNot(self.manager._processes[session_id], original)
        self.assertEqual(self.peak, 1)

    def test_live_seek_does_not_spawn_if_replaced_worker_has_not_stopped(self):
        self._limits(1, 1)
        session_id = self._start("alice", "live")
        self.assertEqual(self._segment("alice", session_id, 0), b"segment 0")
        original = self.manager._processes[session_id]
        with (
            patch.object(self.manager, "_stop_process"),
            self.assertRaises(HTTPException) as rejected,
        ):
            self._segment("alice", session_id, 10)
        self.assertEqual(rejected.exception.status_code, 503)
        self.assertEqual(
            rejected.exception.detail["errorCode"], "PLAYBACK_WORKER_UNAVAILABLE"
        )
        self.assertEqual(self.peak, 1)
        self.assertIs(self.manager._processes[session_id], original)
        self.assertEqual(self._segment("alice", session_id, 0), b"segment 0")

    def test_zero_limits_keep_retained_session_restart_unlimited(self):
        retained = self._start("alice", "complete")
        self._finish("alice", retained)
        self._start("alice", "new")
        self._start("bob", "another")
        self.assertEqual(self._segment("alice", retained, 10), b"segment 10")
        self.assertEqual(self.peak, 3)
