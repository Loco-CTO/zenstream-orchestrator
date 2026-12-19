import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.playback import (
    AUDIO_DATA_SAVER_BITRATE,
    AUDIO_DATA_SAVER_PROFILE,
    PlaybackManager,
    _installed_encoders,
    ffmpeg_path,
    ffprobe_path,
    supported_audio_streaming_profiles,
)
from fastapi import HTTPException


class AudioDataSaverTest(unittest.TestCase):
    def setUp(self):
        self.manager = object.__new__(PlaybackManager)
        self.manager.catalog = MagicMock()
        self.manager.catalog.require_entity.return_value = (
            "track",
            "music",
            None,
            "track",
        )
        self.manager._register_viewer = MagicMock(return_value=None)
        self.manager._transcode = MagicMock(
            return_value={"mode": "audio-transcode", "sessionId": "hls", "url": "/hls"}
        )
        self.manager.access_leases = MagicMock()
        self.manager.access_leases.new_token.return_value = "proof-token"
        self.profile = {
            "audioStreamingProfile": AUDIO_DATA_SAVER_PROFILE,
            "containers": ["mp3", "m4a", "mp4", "matroska"],
            "audioCodecs": ["mp3", "aac"],
            "playbackAccessMode": "lease-v1",
        }

    @staticmethod
    def source(bitrate=96_000, *, identifier="source", cover=False, second=False):
        streams = [
            {"index": 0, "codec_type": "audio", "codec_name": "mp3", "channels": 2}
        ]
        if cover:
            streams.append(
                {
                    "index": 1,
                    "codec_type": "video",
                    "codec_name": "mjpeg",
                    "disposition": {"attached_pic": 1},
                }
            )
        if second:
            streams.append(
                {"index": 2, "codec_type": "audio", "codec_name": "aac", "channels": 2}
            )
        return {
            "id": identifier,
            "bitrate": bitrate,
            "audioCodec": "mp3",
            "container": "mp3",
            "durationSeconds": 12,
            "streams": streams,
        }

    def negotiate(self, *sources, **options):
        self.manager.sources = MagicMock(return_value=list(sources))
        return self.manager.negotiate(
            "user", "track", {**self.profile, **options}, "auth-session"
        )

    def test_compatible_low_total_bitrate_keeps_audio_direct_and_bound_lease(self):
        result = self.negotiate(self.source(cover=True))
        self.assertEqual(result["mode"], "direct")
        self.assertEqual(result["transport"], "direct")
        self.assertEqual(result["mimeType"], "audio/mpeg")
        self.assertEqual(result["audioStreamingProfile"], AUDIO_DATA_SAVER_PROFILE)
        self.assertEqual(result["audioStreamId"], 0)
        self.assertNotIn("audioTargetBitrate", result)
        self.manager._transcode.assert_not_called()
        self.manager.access_leases.create.assert_called_once_with(
            "proof-token", "user", "auth-session", "track", "source"
        )

    def test_unknown_high_or_explicitly_requested_audio_transcodes_without_reselecting_track(
        self,
    ):
        for source, options in (
            (self.source(0), {}),
            (self.source(300_000), {}),
            (self.source(96_000), {"requestedMode": "audio-transcode"}),
            (self.source(96_000), {"forceTranscoding": True}),
            (self.source(96_000, second=True), {"audioStreamId": 2}),
        ):
            with self.subTest(source=source, options=options):
                self.manager._transcode.reset_mock(return_value=True)
                self.manager._transcode.return_value = {
                    "mode": "audio-transcode",
                    "sessionId": "hls",
                }
                result = self.negotiate(
                    self.source(identifier="other"),
                    source,
                    sourceId="source",
                    **options,
                )
                self.assertEqual(result["transport"], "hls")
                self.assertEqual(
                    result["audioStreamingProfile"], AUDIO_DATA_SAVER_PROFILE
                )
                self.assertEqual(result["audioTargetBitrate"], AUDIO_DATA_SAVER_BITRATE)
                self.assertEqual(result["sourceId"], "source")
                selected = options.get("audioStreamId", 0)
                self.assertEqual(result["audioStreamId"], selected)
                args = self.manager._transcode.call_args.args
                self.assertEqual(args[2]["id"], "source")
                self.assertEqual(args[4]["audioStreamId"], selected)
                self.assertEqual(args[6], "audio-transcode")
                self.manager.access_leases.create.assert_called_with(
                    "proof-token", "user", "auth-session", "track", "source", "hls"
                )

    def test_explicit_profile_errors_do_not_negotiate_uncapped_or_wrong_media(self):
        for source, options, code, status in (
            (
                self.source(),
                {"audioStreamingProfile": "other-profile"},
                "UNSUPPORTED_AUDIO_STREAMING_PROFILE",
                400,
            ),
            (self.source(), {"audioStreamId": False}, "INVALID_AUDIO_TRACK", 400),
            (self.source(), {"audioStreamId": 2}, "INVALID_AUDIO_TRACK", 400),
            (
                self.source(),
                {"requestedMode": "video-transcode"},
                "AUDIO_STREAMING_PROFILE_CONFLICT",
                400,
            ),
            (
                self.source(320_000),
                {"directPlayOnly": True},
                "DIRECT_PLAY_UNAVAILABLE",
                409,
            ),
            (
                self.source(320_000),
                {"audioCodecs": ["mp3"], "audioStreamId": 0},
                "AUDIO_STREAMING_PROFILE_CONFLICT",
                409,
            ),
        ):
            with self.subTest(options=options):
                with self.assertRaises(HTTPException) as failure:
                    self.negotiate(source, **options)
                self.assertEqual(failure.exception.status_code, status)
                self.assertEqual(failure.exception.detail["code"], code)
        clip = self.source()
        clip["streams"].append(
            {"index": 1, "codec_type": "video", "codec_name": "h264"}
        )
        with self.assertRaises(HTTPException) as failure:
            self.negotiate(clip)
        self.assertEqual(
            failure.exception.detail["code"],
            "AUDIO_STREAMING_PROFILE_UNSUPPORTED_SOURCE",
        )
        self.manager.catalog.require_entity.return_value = (
            "movie",
            "movies",
            None,
            "movie",
        )
        with self.assertRaises(HTTPException) as failure:
            self.negotiate(self.source())
        self.assertEqual(
            failure.exception.detail["code"],
            "AUDIO_STREAMING_PROFILE_UNSUPPORTED_SOURCE",
        )
        self.manager._transcode.assert_not_called()
        self.manager.access_leases.create.assert_not_called()

    def test_legacy_negotiation_and_keys_keep_the_original_behavior(self):
        source = self.source(300_000)
        legacy = self.negotiate(source, audioStreamingProfile=None)
        self.assertEqual(legacy["mode"], "direct")
        for field in ("audioStreamingProfile", "transport", "audioTargetBitrate"):
            self.assertNotIn(field, legacy)
        base = {"audioStreamId": 0, "requestedMode": "audio-transcode"}
        self.assertNotEqual(
            self.manager._transcode_key("user", "track", source, base),
            self.manager._transcode_key(
                "user",
                "track",
                source,
                {**base, **self.profile},
                transcode_mode="audio-transcode",
            ),
        )

    def test_capability_is_conservative_and_cached_by_encoder_binary(self):
        self.addCleanup(_installed_encoders.cache_clear)
        _installed_encoders.cache_clear()
        with patch(
            "app.playback.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess([], 0, " A..... libopus opus\n", ""),
                subprocess.CompletedProcess([], 0, " A..... aac AAC\n", ""),
                OSError("not installed"),
            ],
        ) as run:
            self.assertEqual(supported_audio_streaming_profiles(None), [])
            self.assertEqual(supported_audio_streaming_profiles("no-aac"), [])
            self.assertEqual(
                supported_audio_streaming_profiles("with-aac"),
                [AUDIO_DATA_SAVER_PROFILE, "audio-96k-v1"],
            )
            self.assertEqual(
                supported_audio_streaming_profiles("with-aac"),
                [AUDIO_DATA_SAVER_PROFILE, "audio-96k-v1"],
            )
            self.assertEqual(supported_audio_streaming_profiles("missing"), [])
            self.assertEqual(run.call_count, 3)

    @unittest.skipUnless(
        ffmpeg_path() and ffprobe_path(), "FFmpeg tools are unavailable"
    )
    def test_real_audio_saver_hls_maps_selected_track_and_targets_128k_without_video(
        self,
    ):
        ffmpeg, ffprobe = ffmpeg_path(), ffprobe_path()
        if not supported_audio_streaming_profiles(ffmpeg):
            self.skipTest("FFmpeg AAC encoder is unavailable")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            source_file = path / "two-track.mkv"
            subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=180:sample_rate=48000",
                    "-f",
                    "lavfi",
                    "-i",
                    "anoisesrc=color=white:seed=23:sample_rate=48000",
                    "-map",
                    "0:a",
                    "-map",
                    "1:a",
                    "-t",
                    "9",
                    "-c:a",
                    "flac",
                    str(source_file),
                ],
                check=True,
                timeout=20,
                capture_output=True,
            )
            src = self.source(580_000, cover=True)
            src["streams"][1]["index"] = 2
            src["streams"].insert(
                1,
                {
                    "index": 1,
                    "codec_type": "audio",
                    "codec_name": "flac",
                    "channels": 1,
                },
            )
            spec = {
                "source": src,
                "profile": {**self.profile, "audioStreamId": 1},
                "mode": "audio-transcode",
                "executable": ffmpeg,
                "path": source_file,
            }
            command = self.manager._build_ffmpeg_command(spec, path, 0)
            self.assertIn("-vn", command)
            self.assertEqual(command[command.index("-map") + 1], "0:1")
            self.assertEqual(command[command.index("-b:a") + 1], "128000")
            subprocess.run(command, check=True, timeout=20, capture_output=True)
            segment = path / "segment-000001.ts"
            probed = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_streams",
                    "-show_packets",
                    "-of",
                    "json",
                    str(segment),
                ],
                check=True,
                timeout=20,
                capture_output=True,
            )
            rendered = json.loads(probed.stdout)
            self.assertEqual(
                [
                    (stream["codec_type"], stream["codec_name"])
                    for stream in rendered["streams"]
                ],
                [("audio", "aac")],
            )
            packets = rendered["packets"]
            average = (
                8
                * sum(int(item["size"]) for item in packets)
                / sum(float(item["duration_time"]) for item in packets)
            )
            # Broadband second track should target ~128kbps; tone or legacy
            # 192kbps are far enough away to catch most accidental substitutions.
            self.assertGreater(average, 110_000)
            self.assertLess(average, 145_000)
