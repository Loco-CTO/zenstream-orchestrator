import json
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.playback import PlaybackManager
from app.playback_diagnostics import PlaybackStartupDiagnostics, log_negotiate
from fastapi import HTTPException

PREFIX = "playback_startup "
CORRELATION = re.compile(r"[0-9a-f]{24}\Z")
PRIVATE = "secret-user-account raw-auth-token /private/media/movie?access=private"


def events(records):
    return [
        json.loads(record.getMessage().removeprefix(PREFIX))
        for record in records
        if record.getMessage().startswith(PREFIX)
    ]


class PlaybackStartupDiagnosticsTest(unittest.TestCase):
    def test_negotiation_preserves_success_and_known_error_with_safe_elapsed_fields(
        self,
    ):
        manager = object.__new__(PlaybackManager)
        response = {
            "mode": "direct",
            "sessionState": "ready",
            "url": PRIVATE,
            "sourceId": PRIVATE,
            "playbackLeaseToken": PRIVATE,
        }
        exception = HTTPException(
            429,
            detail={"code": "TRANSCODE_LIMIT_REACHED", "message": PRIVATE},
            headers={"Retry-After": "5"},
        )
        with (
            patch.object(manager, "_negotiate", side_effect=[response, exception]),
            patch(
                "app.playback_diagnostics.time.monotonic_ns",
                side_effect=[1_000_000, 6_999_999, 9_000_000, 13_000_000],
            ),
            self.assertLogs("zenstream.playback", "INFO") as captured,
        ):
            self.assertIs(
                manager.negotiate(PRIVATE, PRIVATE, {"engine": PRIVATE}), response
            )
            with self.assertRaises(HTTPException) as raised:
                manager.negotiate(PRIVATE, PRIVATE, {"engine": PRIVATE})
            self.assertIs(raised.exception, exception)
        results = events(captured.records)
        self.assertEqual(len(results), 2)
        self.assertEqual([row["stage"] for row in results], ["negotiate", "negotiate"])
        self.assertEqual([row["mode"] for row in results], ["direct", "unknown"])
        self.assertEqual([row["reason"] for row in results], ["ready", "capacity"])
        self.assertEqual([row["elapsed_ms"] for row in results], [5, 4])
        for row in results:
            self.assertEqual(
                set(row), {"stage", "mode", "reason", "elapsed_ms", "correlation"}
            )
            self.assertRegex(row["correlation"], CORRELATION)
        self.assertNotEqual(results[0]["correlation"], results[1]["correlation"])
        self.assertNotIn(PRIVATE, str(captured.output))

    def test_only_allowlisted_fields_even_when_mode_identifiers_and_errors_are_unknown(
        self,
    ):
        with self.assertLogs("zenstream.playback", "INFO") as captured:
            log_negotiate(
                0,
                result={
                    "sessionId": PRIVATE,
                    "mode": PRIVATE,
                    "sessionState": "starting",
                },
            )
            log_negotiate(0, error=HTTPException(400, {"code": [PRIVATE]}))
            log_negotiate(0, error=RuntimeError(PRIVATE))
            startup = PlaybackStartupDiagnostics(PRIVATE, PRIVATE)
            startup.readiness(PRIVATE)
            startup.first_segment()
        results = events(captured.records)
        self.assertEqual([row["mode"] for row in results], ["unknown"] * 5)
        self.assertEqual(
            [row["reason"] for row in results],
            ["preparing", "invalid_request", "internal_error", "worker_ended", "ready"],
        )
        for piece in PRIVATE.split():
            self.assertNotIn(piece, str(captured.output))
        self.assertEqual(results[0]["correlation"], results[3]["correlation"])
        self.assertEqual(results[3]["correlation"], results[4]["correlation"])
        self.assertNotEqual(results[0]["correlation"], results[1]["correlation"])

    def test_concurrent_retries_and_worker_results_emit_each_stage_once(self):
        session = PlaybackStartupDiagnostics("raw-session-id", "video-transcode")
        with (
            self.assertLogs("zenstream.playback", "INFO") as captured,
            ThreadPoolExecutor(8) as pool,
        ):
            futures = [
                pool.submit(
                    session.first_segment
                    if index % 2
                    else lambda: session.readiness("ready")
                )
                for index in range(64)
            ]
            for future in futures:
                future.result(timeout=2)
        rows = sorted(events(captured.records), key=lambda row: row["stage"])
        self.assertEqual([row["stage"] for row in rows], ["first_segment", "readiness"])
        self.assertEqual(rows[0]["correlation"], rows[1]["correlation"])
        self.assertNotIn("raw-session-id", str(captured.output))

    def test_segment_metric_tracks_first_authorized_response_not_playlist_or_retry(
        self,
    ):
        raw_session_id = "user-internal-session"
        manager = object.__new__(PlaybackManager)
        manager.db = MagicMock()
        manager._cleanup_expired = MagicMock()
        startup = PlaybackStartupDiagnostics(raw_session_id, "remux")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            playlist = root / "master.m3u8"
            playlist.write_text("#EXTM3U")
            segment = root / "segment-000002.ts"
            manager.db.execute.side_effect = [
                [],
                [(folder, "ready", None, None)],
                None,
                [(folder, "ready", None, None)],
                [(folder, "ready", None, None)],
                None,
                [(folder, "ready", None, None)],
                None,
            ]
            manager._ensure_segment = MagicMock(
                side_effect=HTTPException(
                    503, {"errorCode": "HLS_SEGMENT_TIMEOUT", "errorDetail": PRIVATE}
                )
            )
            with (
                patch.dict(
                    manager._session_specs,
                    {raw_session_id: {"startup_diagnostics": startup}},
                ),
                self.assertLogs("zenstream.playback", "DEBUG") as captured,
            ):
                with self.assertRaises(HTTPException):
                    manager.session_file("wrong-user", raw_session_id, segment.name)
                self.assertEqual(
                    manager.session_file("user", raw_session_id, playlist.name),
                    playlist,
                )
                with self.assertRaises(HTTPException):
                    manager.session_file("user", raw_session_id, segment.name)
                segment.write_bytes(b"synthetic output")
                for _ in range(2):
                    self.assertEqual(
                        manager.session_file("user", raw_session_id, segment.name),
                        segment,
                    )
        rows = events(captured.records)
        self.assertEqual(
            [(row["stage"], row["reason"]) for row in rows],
            [("first_segment", "timeout"), ("first_segment", "ready")],
        )
        self.assertEqual(rows[0]["correlation"], rows[1]["correlation"])
        self.assertNotIn(raw_session_id, json.dumps(rows))

    def test_readiness_uses_initial_worker_timestamp_and_handles_timeout(self):
        manager = object.__new__(PlaybackManager)
        manager.db = MagicMock()
        manager._publish_worker_segments = MagicMock()
        manager._playlist_snapshot = MagicMock(
            return_value={"playlistReady": True, "segmentCount": 1}
        )
        manager._stop_process = MagicMock()
        process = MagicMock()
        process.poll.return_value = None
        one = PlaybackStartupDiagnostics("ready-session", "audio-transcode")
        two = PlaybackStartupDiagnostics("timeout-session", "audio-transcode")
        with (
            patch.dict(
                manager._session_workers,
                {
                    key: {"generation": 2, "process": process}
                    for key in ("ready-session", "timeout-session")
                },
            ),
            patch(
                "app.playback_diagnostics.time.monotonic_ns",
                side_effect=[one.start_ns + 750_100_000, two.start_ns + 30_501_000_000],
            ),
            self.assertLogs("zenstream.playback", "INFO") as captured,
        ):
            manager._monitor_startup(
                "ready-session", Path("/never/logged"), process, 2, one
            )
            with patch("app.playback.time.monotonic", side_effect=[0, 31]):
                manager._monitor_startup(
                    "timeout-session", Path("/never/logged"), process, 2, two
                )
        rows = events(captured.records)
        self.assertEqual(
            [(row["stage"], row["reason"], row["elapsed_ms"]) for row in rows],
            [("readiness", "ready", 750), ("readiness", "timeout", 30501)],
        )
        self.assertNotIn("/never/logged", json.dumps(rows))
