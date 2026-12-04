import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.playback import (
    PlaybackManager,
    _installed_encoders,
    ffmpeg_path,
    ffprobe_path,
    supported_audio_streaming_profiles,
    supported_video_streaming_profiles,
)
from fastapi import HTTPException

P480 = "video-480p-v1"
P720 = "video-720p-v1"


class InitialVideoProfileTest(unittest.TestCase):
    def setUp(self):
        self.manager = object.__new__(PlaybackManager)
        self.manager._register_viewer = MagicMock(return_value=None)
        self.manager._transcode = MagicMock(
            return_value={"mode": "video-transcode", "sessionId": "hls"}
        )
        self.manager.access_leases = MagicMock()
        self.manager.access_leases.new_token.return_value = "proof-token"
        self.main = {
            "id": "another-edition",
            "container": "mp4",
            "durationSeconds": 12,
            "width": 1920,
            "height": 1080,
            "videoCodec": "h264",
            "audioCodec": "aac",
            "streams": [
                {"codec_type": "video", "index": 4, "width": 1920, "height": 1080},
                {"codec_type": "audio", "index": 8},
                {"codec_type": "audio", "index": 9},
                {"codec_type": "subtitle", "index": 30, "fileId": "selected-srt"},
            ],
        }
        self.other = {
            **self.main,
            "id": "default-edition",
            "streams": self.main["streams"][:2],
        }
        self.manager.sources = MagicMock(return_value=[self.other, self.main])

    def request(self, **options):
        return self.manager.negotiate(
            "user",
            "movie",
            {
                "videoStreamingProfile": P480,
                "sourceId": self.main["id"],
                "playbackAccessMode": "lease-v1",
                **options,
            },
            "auth-session",
        )

    def assert_error(self, status, code, **options):
        with self.assertRaises(HTTPException) as context:
            self.request(**options)
        self.assertEqual(context.exception.status_code, status)
        self.assertEqual(context.exception.detail["code"], code)
        self.manager._transcode.assert_not_called()

    def test_explicit_capped_hls_from_exact_edition_with_numeric_track_and_lease(self):
        self.manager._transcode.return_value.update(source=self.main)
        result = self.request(
            audioStreamId=9, maxWidth=640, requestedMode="video-transcode"
        )
        self.assertEqual(result["sourceId"], self.main["id"])
        self.assertEqual(result["audioStreamId"], 9)
        self.assertEqual(result["videoStreamingProfile"], P480)
        self.assertEqual(result["transport"], "hls")
        self.assertEqual(result["mode"], "video-transcode")
        self.assertEqual(result["videoTargetBitrate"], 1_000_000)
        self.assertEqual(result["videoEncoderMaxBitrate"], 1_250_000)
        self.assertEqual(result["audioTargetBitrate"], 128_000)
        self.assertEqual(result["source"]["streams"][-1]["fileId"], "selected-srt")
        _, _, source, _, profile, _, mode = self.manager._transcode.call_args.args
        self.assertEqual(source, self.main)
        self.assertEqual(mode, "video-transcode")
        self.assertEqual(profile["_videoWidthLimit"], 640)
        self.assertEqual(profile["audioStreamId"], 9)
        self.manager.access_leases.create.assert_called_once_with(
            "proof-token", "user", "auth-session", "movie", self.main["id"], "hls"
        )

    def test_omission_preserves_legacy_direct_and_silent_video_has_no_audio_ack(self):
        result = self.request(videoStreamingProfile=None)
        self.assertEqual(result["mode"], "direct")
        self.assertNotIn("transport", result)
        self.assertNotIn("videoStreamingProfile", result)
        self.manager._transcode.assert_not_called()
        self.main["streams"] = self.main["streams"][:1]
        result = self.request(videoStreamingProfile=P720, audioCodecs=[])
        self.assertIsNone(result["audioStreamId"])
        self.assertNotIn("audioTargetBitrate", result)
        self.assertEqual(result["videoTargetBitrate"], 2_000_000)

    def test_rejects_unknown_profile_conflicts_and_exact_track_mismatch(self):
        for status, code, profile in (
            (400, "UNSUPPORTED_VIDEO_STREAMING_PROFILE", {"videoStreamingProfile": []}),
            (
                400,
                "UNSUPPORTED_VIDEO_STREAMING_PROFILE",
                {"videoStreamingProfile": "4K"},
            ),
            (400, "INVALID_AUDIO_TRACK", {"audioStreamId": "9"}),
            (400, "INVALID_AUDIO_TRACK", {"audioStreamId": True}),
            (
                400,
                "INVALID_AUDIO_TRACK",
                {"audioStreamId": 9, "sourceId": self.other["id"]},
            ),
            (
                400,
                "VIDEO_STREAMING_PROFILE_CONFLICT",
                {"audioStreamingProfile": "data-saver-v1"},
            ),
            (400, "VIDEO_STREAMING_PROFILE_CONFLICT", {"requestedMode": "remux"}),
            (
                400,
                "VIDEO_STREAMING_PROFILE_CONFLICT",
                {"requestedMode": "audio-transcode"},
            ),
            (400, "VIDEO_STREAMING_PROFILE_CONFLICT", {"maxWidth": 1}),
            (409, "DIRECT_PLAY_UNAVAILABLE", {"directPlayOnly": True}),
            (
                409,
                "VIDEO_STREAMING_PROFILE_CONFLICT",
                {"maxStreamingBitrate": 1_377_999},
            ),
            (409, "VIDEO_STREAMING_PROFILE_CONFLICT", {"videoCodecs": ["av1"]}),
            (409, "VIDEO_STREAMING_PROFILE_CONFLICT", {"maxAudioChannels": 1}),
        ):
            with self.subTest(profile=profile):
                self.assert_error(status, code, **profile)

    def test_known_hdr_attachment_and_missing_video_probe_fail_closed(self):
        original = self.main["streams"][0]
        for changes in (
            {"color_transfer": "smpte2084"},
            {"color_transfer": "arib-std-b67"},
            {"side_data_list": [{"side_data_type": "DOVI configuration record"}]},
            {"disposition": {"attached_pic": 1}},
            {"width": None},
        ):
            with self.subTest(changes=changes):
                self.main["streams"][0] = {**original, **changes}
                self.assert_error(409, "VIDEO_STREAMING_PROFILE_UNSUPPORTED_SOURCE")

    def test_reuse_is_distinct_from_legacy_alternate_profiles_and_audio_tracks(self):
        def key(**profile):
            return PlaybackManager._transcode_key(
                "user", "movie", self.main, profile, transcode_mode="video-transcode"
            )

        def normalized(name, **options):
            return self.manager._video_streaming_request(
                self.main, {"videoStreamingProfile": name, **options}
            )

        first = key(**normalized(P480))
        self.assertEqual(first, key(**normalized(P480, maxWidth=854, audioStreamId=8)))
        self.assertEqual(first, key(**normalized(P480, maxStreamingBitrate=1_378_000)))
        self.assertNotEqual(first, key(audioStreamId=8))
        self.assertNotEqual(first, key(**normalized(P720)))
        self.assertNotEqual(first, key(**normalized(P480, audioStreamId=9)))
        self.assertNotEqual(first, key(**normalized(P480, maxWidth=640)))

    def test_shared_encoder_probe_does_not_advertise_video_on_audio_only_build(self):
        self.addCleanup(_installed_encoders.cache_clear)
        _installed_encoders.cache_clear()
        with patch(
            "app.playback.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess([], 0, " A..... aac AAC\n", ""),
                subprocess.CompletedProcess(
                    [], 0, " V....D libx264 H.264\n A..... aac AAC\n", ""
                ),
            ],
        ) as run:
            self.assertEqual(supported_video_streaming_profiles("aac-only"), [])
            self.assertEqual(
                supported_audio_streaming_profiles("aac-only"), ["data-saver-v1"]
            )
            self.assertEqual(supported_video_streaming_profiles("video"), [P480, P720])
            self.assertEqual(
                supported_audio_streaming_profiles("video"), ["data-saver-v1"]
            )
            self.assertEqual(supported_video_streaming_profiles(None), [])
            self.assertEqual(run.call_count, 2)


@unittest.skipUnless(
    ffmpeg_path()
    and ffprobe_path()
    and supported_video_streaming_profiles(ffmpeg_path()),
    "FFmpeg with libx264/AAC and FFprobe are required",
)
class RealVideoProfileTest(unittest.TestCase):
    def test_output_is_even_bound_and_never_upscaled_landscape_portrait_and_anamorphic(
        self,
    ):
        ffmpeg, ffprobe = ffmpeg_path(), ffprobe_path()
        manager = object.__new__(PlaybackManager)
        cases = [
            ("960x540", "1/1", P480, (854, 480), 16 / 9),
            ("540x960", "1/1", P480, (480, 854), 9 / 16),
            ("319x237", "1/1", P720, (318, 236), 319 / 237),
            ("960x720", "4/3", P480, (854, 480), 16 / 9),
        ]
        with tempfile.TemporaryDirectory() as folder:
            for shape, sar, name, bounds, aspect in cases:
                with self.subTest(shape=shape, sar=sar, profile=name):
                    root = Path(folder)
                    original = root / f"{shape}.mkv"
                    subprocess.run(
                        [
                            ffmpeg,
                            "-y",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-f",
                            "lavfi",
                            "-i",
                            f"testsrc=size={shape}:rate=8",
                            "-t",
                            "2",
                            "-vf",
                            f"setsar={sar}",
                            "-c:v",
                            "ffv1",
                            str(original),
                        ],
                        capture_output=True,
                        check=True,
                        timeout=20,
                    )
                    width, height = map(int, shape.split("x"))
                    source = {
                        "id": shape,
                        "durationSeconds": 2,
                        "streams": [
                            {
                                "codec_type": "video",
                                "index": 0,
                                "width": width,
                                "height": height,
                            }
                        ],
                    }
                    profile = manager._video_streaming_request(
                        source, {"videoStreamingProfile": name}
                    )
                    out = root / shape
                    out.mkdir()
                    command = manager._build_ffmpeg_command(
                        {
                            "mode": "video-transcode",
                            "profile": profile,
                            "source": source,
                            "executable": ffmpeg,
                            "path": original,
                        },
                        out,
                        0,
                    )
                    result = subprocess.run(
                        command, capture_output=True, timeout=25, check=False
                    )
                    self.assertEqual(result.returncode, 0, result.stderr.decode())
                    probe = subprocess.run(
                        [
                            ffprobe,
                            "-v",
                            "error",
                            "-show_streams",
                            "-of",
                            "json",
                            str(out / "segment-000000.ts"),
                        ],
                        capture_output=True,
                        check=True,
                        timeout=10,
                    )
                    [stream] = json.loads(probe.stdout)["streams"]
                    self.assertEqual(stream["codec_name"], "h264")
                    self.assertEqual(stream["pix_fmt"], "yuv420p")
                    self.assertGreater(stream["width"], 0)
                    self.assertGreater(stream["height"], 0)
                    self.assertLessEqual(stream["width"], min(width, bounds[0]))
                    self.assertLessEqual(stream["height"], min(height, bounds[1]))
                    self.assertEqual(
                        (stream["width"] % 2, stream["height"] % 2), (0, 0)
                    )
                    numerator, denominator = map(
                        int, stream["display_aspect_ratio"].split(":")
                    )
                    self.assertAlmostEqual(numerator / denominator, aspect, delta=0.02)
