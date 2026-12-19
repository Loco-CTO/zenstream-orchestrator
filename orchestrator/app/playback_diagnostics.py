"""Bounded, process-local diagnostics for authenticated playback startup."""

from __future__ import annotations

import hmac
import json
import secrets
import time
from threading import Lock

from app.logging_config import get_logger
from fastapi import HTTPException

logger = get_logger("playback")
_CORRELATION_KEY = secrets.token_bytes(32)
_MODES = {"direct", "remux", "audio-transcode", "video-transcode"}
_READINESS_REASONS = {"ready", "worker_ended", "worker_changed", "timeout"}
_ERROR_CODES = {
    "MEDIA_NOT_READY": "source_not_ready",
    "DIRECT_PLAY_UNAVAILABLE": "unsupported",
    "AUDIO_STREAMING_PROFILE_UNSUPPORTED_SOURCE": "unsupported",
    "VIDEO_STREAMING_PROFILE_UNSUPPORTED_SOURCE": "unsupported",
    "AUDIO_STREAMING_PROFILE_CONFLICT": "unsupported",
    "VIDEO_STREAMING_PROFILE_CONFLICT": "unsupported",
    "TRANSCODE_LIMIT_REACHED": "capacity",
    "FFMPEG_UNAVAILABLE": "tools_unavailable",
    "AUDIO_STREAMING_PROFILE_UNAVAILABLE": "tools_unavailable",
    "VIDEO_STREAMING_PROFILE_UNAVAILABLE": "tools_unavailable",
    "PLAYBACK_WORKER_REGISTRATION_FAILED": "worker_unavailable",
    "PLAYBACK_WORKER_UNAVAILABLE": "worker_unavailable",
    "FFMPEG_FAILED": "worker_unavailable",
    "TRANSCODE_START_TIMEOUT": "timeout",
    "HLS_SEGMENT_TIMEOUT": "timeout",
}


def _log(stage: str, reason: str, mode: str, correlation: str, start_ns: int) -> None:
    # Never interpolate inputs, FFmpeg stderr, HTTP details, or identifiers.
    # Only fields constructed here reach this event, regardless of the existing
    # application logger's fallback redaction.
    logger.info(
        "playback_startup %s",
        json.dumps(
            {
                "stage": stage,
                "reason": reason,
                "mode": mode,
                "correlation": correlation,
                "elapsed_ms": max(0, time.monotonic_ns() - start_ns) // 1_000_000,
            },
            separators=(",", ":"),
        ),
    )


def _mode(value: object) -> str:
    return value if isinstance(value, str) and value in _MODES else "unknown"


def _error_reason(error: Exception | None) -> str:
    if not isinstance(error, HTTPException):
        return "internal_error"
    if isinstance(error.detail, dict):
        code = error.detail.get("code") or error.detail.get("errorCode")
        if isinstance(code, str) and code in _ERROR_CODES:
            return _ERROR_CODES[code]
    if error.status_code in {401, 403, 404}:
        return "not_available"
    if error.status_code == 429:
        return "capacity"
    if 400 <= error.status_code < 500:
        return "invalid_request"
    return "internal_error"


def _correlation(session_id: str) -> str:
    return hmac.digest(_CORRELATION_KEY, session_id.encode("utf-8"), "sha256").hex()[
        :24
    ]


def log_negotiate(
    start_ns: int, *, result: dict | None = None, error: Exception | None = None
) -> None:
    if result is None:
        _log(
            "negotiate",
            _error_reason(error),
            "unknown",
            secrets.token_hex(12),
            start_ns,
        )
        return
    session_id = result.get("sessionId")
    _log(
        "negotiate",
        "preparing" if result.get("sessionState") == "starting" else "ready",
        _mode(result.get("mode")),
        _correlation(session_id)
        if isinstance(session_id, str)
        else secrets.token_hex(12),
        start_ns,
    )


class PlaybackStartupDiagnostics:
    """At most three records, with lifetime bounded by the live HLS spec."""

    def __init__(self, session_id: str, mode: str) -> None:
        self.start_ns = time.monotonic_ns()
        self.correlation = _correlation(session_id)
        self.mode = _mode(mode)
        self.monitor_started = False  # Assigned within PlaybackManager's worker lock.
        self._readiness_reported = False
        self._segment_reported = False
        self._segment_failure_reported = False
        self._lock = Lock()

    def readiness(self, reason: str) -> None:
        with self._lock:
            if self._readiness_reported:
                return
            self._readiness_reported = True
        reason = reason if reason in _READINESS_REASONS else "worker_ended"
        _log("readiness", reason, self.mode, self.correlation, self.start_ns)

    def first_segment(self) -> None:
        if self._segment_reported:  # Avoid locks on the steady-state media path.
            return
        # A transient rejected segment request should not consume the one
        # observation of the first file successfully resolved for a response.
        with self._lock:
            if self._segment_reported:
                return
            self._segment_reported = True
        _log("first_segment", "ready", self.mode, self.correlation, self.start_ns)

    def first_segment_failed(self, error: HTTPException) -> None:
        if self._segment_reported or self._segment_failure_reported:
            return
        reason = _error_reason(error)
        if reason not in {"timeout", "capacity", "worker_unavailable"}:
            return
        with self._lock:
            if self._segment_reported or self._segment_failure_reported:
                return
            self._segment_failure_reported = True
        _log("first_segment", reason, self.mode, self.correlation, self.start_ns)
