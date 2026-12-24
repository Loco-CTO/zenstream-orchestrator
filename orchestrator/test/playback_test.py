import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.playback import PlaybackManager, _mutagen_audio_probe
from fastapi import HTTPException


class PlaybackTest(unittest.TestCase):
    def test_detail_source_backfill_coalesces_repeated_header_reads(self):
        from app.metadata_services import MetadataAssetExecutor

        executor = MetadataAssetExecutor(max_workers=1)
        manager = MagicMock()
        manager._source_rows.return_value = []
        try:
            with (
                patch("app.metadata_services.asset_executor", executor),
                patch("app.playback.PlaybackManager", return_value=manager),
            ):
                PlaybackManager.schedule_detail_source(manager, "video")
                PlaybackManager.schedule_detail_source(manager, "video")
                executor.drain(2)
                manager.probe_entity.assert_called_once_with("video")
        finally:
            executor.shutdown()

    def test_mutagen_audio_probe_returns_playback_source_shape(self):
        info = SimpleNamespace(
            length=123.5,
            bitrate=900_000,
            sample_rate=96_000,
            channels=2,
            codec="FLAC",
        )
        fake_mutagen = SimpleNamespace(
            File=lambda path, easy=False: SimpleNamespace(info=info)
        )
        with patch.dict(sys.modules, {"mutagen": fake_mutagen}):
            value = _mutagen_audio_probe(Path("album/track.flac"))

        self.assertEqual(value["format"]["format_name"], "flac")
        self.assertEqual(value["format"]["duration"], 123.5)
        self.assertEqual(value["streams"][0]["codec_name"], "flac")
        self.assertEqual(value["streams"][0]["channels"], 2)

    def test_mutagen_audio_probe_detects_ogg_opus_from_info_type(self):
        class OggOpusInfo(SimpleNamespace):
            pass

        info = OggOpusInfo(length=4, bitrate=128_000, sample_rate=48_000, channels=2)
        fake_mutagen = SimpleNamespace(
            File=lambda path, easy=False: SimpleNamespace(info=info)
        )
        with patch.dict(sys.modules, {"mutagen": fake_mutagen}):
            value = _mutagen_audio_probe(Path("album/track.ogg"))

        self.assertEqual(value["streams"][0]["codec_name"], "opus")

    def test_probe_entity_can_prepare_source_and_language_writes_without_committing(
        self,
    ):
        manager = object.__new__(PlaybackManager)
        manager.db = MagicMock()
        manager.db.execute.side_effect = [[(1,)], [(1,)]]
        pending_writes = []
        payload = {
            "format": {
                "format_name": "flac",
                "duration": "12.5",
                "bit_rate": "900000",
            },
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": "flac",
                    "tags": {"language": "eng"},
                }
            ],
        }

        with tempfile.TemporaryDirectory() as directory:
            track = Path(directory) / "track.flac"
            track.touch()
            values = manager.probe_entity(
                "track-1",
                audio_probes={"track.flac": payload},
                media_file_rows=[("file-1", directory, "track.flac")],
                pending_writes=pending_writes,
            )

        self.assertEqual(values[0]["durationSeconds"], 12.5)
        self.assertTrue(any("media_sources" in query for query, _ in pending_writes))
        self.assertTrue(
            any("media_track_languages" in query for query, _ in pending_writes)
        )
        self.assertEqual(manager.db.write_many.call_count, 0)

    def test_progressive_playlist_is_ready_only_with_playlist_and_segment(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self.assertFalse(PlaybackManager._startup_ready(output))
            (output / "master.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
            self.assertFalse(PlaybackManager._startup_ready(output))
            (output / "segment-000000.ts").write_bytes(b"segment")
            self.assertTrue(PlaybackManager._startup_ready(output))

    def test_completed_playlist_is_finalized_as_vod(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "master.m3u8").write_text(
                "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\nsegment-000000.ts\n",
                encoding="utf-8",
            )
            (output / "segment-000000.ts").write_bytes(b"segment")
            PlaybackManager._finalize_playlist("session-1", output)
            playlist = (output / "master.m3u8").read_text(encoding="utf-8")
            self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD", playlist)
            self.assertIn("#EXT-X-ENDLIST", playlist)
            self.assertNotIn("#EXT-X-PLAYLIST-TYPE:EVENT", playlist)
            self.assertFalse((output / "master.m3u8.finalizing").exists())

    def test_public_playlist_owns_full_mpeg_ts_timeline(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            PlaybackManager._write_public_playlist(output, 9.0)
            playlist = (output / "master.m3u8").read_text(encoding="utf-8")
            self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD", playlist)
            self.assertIn("#EXT-X-ENDLIST", playlist)
            self.assertIn("segment-000000.ts", playlist)
            self.assertIn("segment-000001.ts", playlist)
            self.assertIn("segment-000002.ts", playlist)
            self.assertNotIn("init.mp4", playlist)
            self.assertNotIn(".m4s", playlist)

    def test_seek_does_not_change_transcode_session_key(self):
        source = {"id": "source-1", "videoCodec": "hevc", "audioCodec": "aac"}
        profile = {"audioStreamId": 1, "maxStreamingBitrate": 2_000_000}
        self.assertEqual(
            PlaybackManager._transcode_key("u", "e", source, profile, 0.0),
            PlaybackManager._transcode_key("u", "e", source, profile, 120.0),
        )

    def test_segment_names_are_strictly_parsed(self):
        self.assertEqual(PlaybackManager._segment_index("segment-000012.ts"), 12)
        self.assertIsNone(PlaybackManager._segment_index("segment-12.ts.tmp"))
        self.assertIsNone(PlaybackManager._segment_index("../segment-000012.ts"))

    @staticmethod
    def _segment_manager(output):
        manager = object.__new__(PlaybackManager)
        manager.db = MagicMock()
        manager._cleanup_expired = MagicMock()
        manager.db.execute.return_value = [(str(output), "ready", None, None)]
        manager._session_lock = MagicMock(return_value=threading.RLock())
        manager._session_specs = {"session-1": {"output": output}}
        manager._session_workers = {}
        manager._start_worker_locked = MagicMock()
        return manager

    def test_queued_segment_waiter_reuses_published_bytes_across_seek_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            manager = self._segment_manager(output)
            lock = threading.RLock()
            queued = threading.Event()

            @contextmanager
            def acquire_waiter_lock():
                queued.set()
                with lock:
                    yield

            manager._session_lock.side_effect = lambda _: acquire_waiter_lock()
            manager._publish_worker_segments = MagicMock()
            old_worker = output / "worker-000001"
            old_worker.mkdir()
            new_worker = output / "worker-000002"
            new_worker.mkdir()
            filename = "segment-000003.ts"
            staged = old_worker / filename
            staged.write_bytes(b"published bytes")
            (new_worker / filename).write_bytes(b"unpublished replacement")
            (new_worker / "worker.m3u8").write_text(f"#EXTM3U\n{filename}\n")
            manager._session_workers["session-1"] = {
                "generation": 1,
                "worker_dir": old_worker,
            }

            with ThreadPoolExecutor(max_workers=1) as executor:
                with lock:
                    result = executor.submit(
                        manager.session_file, "user-1", "session-1", filename
                    )
                    self.assertTrue(queued.wait(2))
                    staged.replace(output / filename)
                    with manager._lock:
                        manager._session_workers["session-1"] = {
                            "generation": 2,
                            "worker_dir": new_worker,
                        }
                path = result.result(timeout=2)

            self.assertEqual(path, output / filename)
            self.assertEqual(path.read_bytes(), b"published bytes")
            self.assertTrue((new_worker / filename).exists())
            manager._cleanup_expired.assert_called_once_with()
            manager._session_lock.assert_called_once_with("session-1")
            manager._publish_worker_segments.assert_not_called()
            manager._start_worker_locked.assert_not_called()
            calls = manager.db.execute.call_args_list
            self.assertEqual(len(calls), 3)
            self.assertIn("expires_at>?", calls[0].args[0])
            self.assertEqual(calls[0].args[1][:2], ("session-1", "user-1"))
            for call in calls[1:]:
                self.assertIn("SET last_accessed_at=", call.args[0])
                self.assertEqual(call.args[1][1:], ("session-1", "user-1"))

    def test_missing_segment_is_still_published_from_current_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            manager = self._segment_manager(output)
            worker_dir = output / "worker-000002"
            worker_dir.mkdir()
            filename = "segment-000003.ts"
            (worker_dir / filename).write_bytes(b"current worker bytes")
            (worker_dir / "worker.m3u8").write_text(f"#EXTM3U\n{filename}\n")
            manager._session_workers["session-1"] = {
                "generation": 2,
                "worker_dir": worker_dir,
            }

            path = manager.session_file("user-1", "session-1", filename)

            self.assertEqual(path, output / filename)
            self.assertEqual(path.read_bytes(), b"current worker bytes")
            self.assertFalse((worker_dir / filename).exists())
            manager._start_worker_locked.assert_not_called()

    def test_warm_segment_still_requires_an_accessible_active_session(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            filename = "segment-000003.ts"
            (output / filename).write_bytes(b"published bytes")
            for rows in ([], [(str(output), "stopping", None, None)]):
                with self.subTest(rows=rows):
                    manager = self._segment_manager(output)
                    manager.db.execute.return_value = rows
                    with self.assertRaises(HTTPException) as context:
                        manager.session_file("user-1", "session-1", filename)
                    self.assertEqual(context.exception.status_code, 404)
                    manager.db.execute.assert_called_once()
                    manager._session_lock.assert_not_called()

    def test_far_segment_miss_still_restarts_worker_at_requested_index(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            manager = self._segment_manager(output)
            process = MagicMock()
            process.poll.return_value = None
            old_worker = output / "worker-000001"
            old_worker.mkdir()
            (output / "segment-000000.ts").write_bytes(b"earlier segment")
            manager._session_workers["session-1"] = {
                "generation": 1,
                "worker_dir": old_worker,
                "process": process,
                "start_index": 0,
            }

            def restart(session_id, index):
                worker_dir = output / "worker-000002"
                worker_dir.mkdir()
                filename = f"segment-{index:06d}.ts"
                (worker_dir / filename).write_bytes(b"new worker bytes")
                (worker_dir / "worker.m3u8").write_text(f"#EXTM3U\n{filename}\n")
                manager._session_workers[session_id] = {
                    "generation": 2,
                    "worker_dir": worker_dir,
                    "process": process,
                    "start_index": index,
                }

            manager._start_worker_locked.side_effect = restart

            path = manager.session_file("user-1", "session-1", "segment-000010.ts")

            self.assertEqual(path.read_bytes(), b"new worker bytes")
            manager._start_worker_locked.assert_called_once_with("session-1", 10)
            self.assertEqual(
                (output / "segment-000000.ts").read_bytes(), b"earlier segment"
            )

    def test_segment_worker_starts_on_the_source_timeline_without_per_segment_cutoff(
        self,
    ):
        manager = object.__new__(PlaybackManager)
        manager._segment_seconds = 4.0
        spec = {
            "source": {
                "streams": [
                    {"index": 0, "codec_type": "video", "codec_name": "hevc"},
                    {
                        "index": 1,
                        "codec_type": "audio",
                        "codec_name": "aac",
                        "channels": 2,
                    },
                ],
                "width": 1920,
                "height": 1080,
            },
            "profile": {},
            "mode": "video-transcode",
            "executable": "ffmpeg",
            "path": Path("movie.mkv"),
        }
        command = manager._build_ffmpeg_command(spec, Path("worker"), 25)
        self.assertEqual(command[command.index("-ss") + 1], "100.000")
        self.assertNotIn("-to", command)
        self.assertIn("-f", command)
        self.assertEqual(command[command.index("-f") + 1], "hls")
        self.assertNotIn("init.mp4", " ".join(command))
        self.assertNotIn(".m4s", " ".join(command))

    def test_video_transcode_forces_8_bit_main_profile_h264(self):
        manager = object.__new__(PlaybackManager)
        manager._segment_seconds = 4.0
        spec = {
            "source": {
                "streams": [
                    {
                        "index": 0,
                        "codec_type": "video",
                        "codec_name": "hevc",
                        "pix_fmt": "yuv420p10le",
                        "profile": "Main 10",
                    },
                    {
                        "index": 1,
                        "codec_type": "audio",
                        "codec_name": "aac",
                        "channels": 2,
                    },
                ],
                "width": 1920,
                "height": 1080,
            },
            "profile": {},
            "mode": "video-transcode",
            "executable": "ffmpeg",
            "path": Path("movie.mkv"),
        }

        command = manager._build_ffmpeg_command(spec, Path("worker"), 0)

        self.assertEqual(command[command.index("-c:v") + 1], "libx264")
        self.assertEqual(command[command.index("-pix_fmt") + 1], "yuv420p")
        self.assertEqual(command[command.index("-profile:v") + 1], "main")

    def test_worker_finalization_preserves_only_safe_idle_reason_for_stopping(self):
        with tempfile.TemporaryDirectory() as directory:
            for existing_code, expected_code in (
                ("PLAYBACK_IDLE_TIMEOUT", "PLAYBACK_IDLE_TIMEOUT"),
                (None, None),  # Explicit user cancellation.
                ("unknown_internal_reason", None),
            ):
                with self.subTest(existing_code=existing_code):
                    manager = object.__new__(PlaybackManager)
                    manager.db = MagicMock()
                    manager.db.execute.side_effect = [
                        [(directory, "ready", None)],
                        [(directory, "stopping", existing_code)],
                        None,
                    ]
                    manager._publish_worker_segments = MagicMock()
                    process = SimpleNamespace(
                        returncode=-15, stderr=None, wait=lambda: None
                    )
                    with (
                        patch.dict(
                            manager._session_workers,
                            {"session": {"process": process, "generation": 2}},
                        ),
                        self.assertLogs("zenstream.playback", "INFO"),
                    ):
                        manager._watch("user", "session", process, 2)
                    query, params = manager.db.execute.call_args.args
                    self.assertIn("process_id=NULL", query)
                    self.assertEqual(params[0], "stopping")
                    self.assertEqual(params[2:], (expected_code, None, "session", 2))

    def test_failed_session_output_returns_structured_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = object.__new__(PlaybackManager)
            manager.db = MagicMock()
            manager._cleanup_expired = MagicMock()
            manager.db.execute.side_effect = [
                [
                    (
                        str(Path(directory)),
                        "failed",
                        "FFMPEG_FAILED",
                        '{"stage":"ffmpeg"}',
                    )
                ],
            ]
            with self.assertRaises(HTTPException) as context:
                manager.session_file("user-1", "session-1", "master.m3u8")
            self.assertEqual(context.exception.status_code, 502)
            self.assertEqual(context.exception.detail["sessionId"], "session-1")
            self.assertEqual(context.exception.detail["errorCode"], "FFMPEG_FAILED")

    def test_playback_mode_decision_matrix(self):
        self.assertEqual(
            PlaybackManager._playback_mode(
                {"container": "mp4", "videoCodec": "h264", "audioCodec": "aac"},
                {
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                },
            ),
            "direct",
        )

        self.assertEqual(
            PlaybackManager._playback_mode(
                {"container": "mkv", "videoCodec": "h264", "audioCodec": "aac"},
                {
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                },
            ),
            "remux",
        )
        self.assertEqual(
            PlaybackManager._playback_mode(
                {"container": "mp4", "videoCodec": "h264", "audioCodec": "ac3"},
                {
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                },
            ),
            "audio-transcode",
        )
        self.assertEqual(
            PlaybackManager._playback_mode(
                {
                    "container": "mp4",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                    "streams": [
                        {
                            "index": 1,
                            "codec_type": "audio",
                            "codec_name": "aac",
                            "channels": 6,
                        }
                    ],
                },
                {
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                    "audioStreamId": 1,
                    "maxAudioChannels": 2,
                },
            ),
            "audio-transcode",
        )
        self.assertEqual(
            PlaybackManager._playback_mode(
                {"container": "mp4", "videoCodec": "hevc", "audioCodec": "aac"},
                {
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                },
            ),
            "video-transcode",
        )
        self.assertEqual(
            PlaybackManager._playback_mode(
                {
                    "container": "matroska,webm",
                    "videoCodec": "hevc",
                    "audioCodec": "aac",
                },
                {
                    "containers": ["mkv"],
                    "videoCodecs": ["hevc"],
                    "audioCodecs": ["aac"],
                    "maxAudioChannels": 6,
                },
            ),
            "direct",
        )

    def test_audio_playback_mode_decision_matrix(self):
        for container, codec in (
            ("mp3", "mp3"),
            ("flac", "flac"),
            ("ogg", "opus"),
            ("opus", "opus"),
            ("aac", "aac"),
        ):
            with self.subTest(container=container, codec=codec):
                self.assertEqual(
                    PlaybackManager._playback_mode(
                        {"container": container, "audioCodec": codec},
                        {"containers": [container], "audioCodecs": [codec]},
                    ),
                    "direct",
                )
        self.assertEqual(
            PlaybackManager._playback_mode(
                {"container": "flac", "audioCodec": "flac"},
                {"containers": ["mp3"], "audioCodecs": ["flac"]},
            ),
            "remux",
        )
        self.assertEqual(
            PlaybackManager._playback_mode(
                {"container": "m4a", "audioCodec": "alac"},
                {"containers": ["m4a"], "audioCodecs": ["aac"]},
            ),
            "audio-transcode",
        )

    def test_audio_mime_mapping_does_not_use_video_types(self):
        self.assertEqual(
            PlaybackManager._mime({"container": "mp3", "audioCodec": "mp3"}),
            "audio/mpeg",
        )
        self.assertEqual(
            PlaybackManager._mime({"container": "m4a", "audioCodec": "aac"}),
            "audio/mp4",
        )
        self.assertEqual(
            PlaybackManager._mime({"container": "adts", "audioCodec": "aac"}),
            "audio/aac",
        )
        self.assertEqual(
            PlaybackManager._mime({"container": "matroska", "audioCodec": "flac"}),
            "audio/x-matroska",
        )

    def test_audio_only_ffmpeg_command_disables_video(self):
        manager = object.__new__(PlaybackManager)
        manager._segment_seconds = 4.0
        spec = {
            "source": {
                "container": "m4a",
                "audioCodec": "alac",
                "streams": [
                    {
                        "index": 0,
                        "codec_type": "audio",
                        "codec_name": "alac",
                        "channels": 2,
                    }
                ],
            },
            "profile": {},
            "mode": "audio-transcode",
            "executable": "ffmpeg",
            "path": Path("track.m4a"),
        }

        command = manager._build_ffmpeg_command(spec, Path("worker"), 0)

        self.assertIn("-vn", command)
        self.assertNotIn("0:v:0", command)
        self.assertNotIn("-c:v", command)
        self.assertEqual(command[command.index("-c:a") + 1], "aac")

    def test_audio_remux_preserves_original_stream(self):
        manager = object.__new__(PlaybackManager)
        manager._segment_seconds = 4.0
        spec = {
            "source": {
                "container": "flac",
                "audioCodec": "flac",
                "streams": [
                    {
                        "index": 0,
                        "codec_type": "audio",
                        "codec_name": "flac",
                        "channels": 2,
                    }
                ],
            },
            "profile": {"audioCodecs": ["flac"], "containers": ["mp4"]},
            "mode": "remux",
            "executable": "ffmpeg",
            "path": Path("track.flac"),
        }

        command = manager._build_ffmpeg_command(spec, Path("worker"), 0)

        self.assertIn("-vn", command)
        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertNotIn("-c:v", command)

    def test_bitrate_limit_requires_video_transcode(self):
        self.assertEqual(
            PlaybackManager._playback_mode(
                {
                    "container": "mkv",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                    "bitrate": 8_000_000,
                },
                {
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                    "maxStreamingBitrate": 2_000_000,
                },
            ),
            "video-transcode",
        )
        self.assertEqual(
            PlaybackManager._playback_mode(
                {
                    "container": "mkv",
                    "videoCodec": "h264",
                    "audioCodec": "ac3",
                    "bitrate": 8_000_000,
                },
                {
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                    "maxStreamingBitrate": 2_000_000,
                },
            ),
            "video-transcode",
        )

    def test_requested_audio_transcode_recovers_media3_audio_renderer_failure(self):
        self.assertEqual(
            PlaybackManager._playback_mode(
                {
                    "container": "mp4",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                    "streams": [
                        {"index": 0, "codec_type": "video", "codec_name": "h264"},
                        {"index": 1, "codec_type": "audio", "codec_name": "aac"},
                    ],
                },
                {
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                    "requestedMode": "audio-transcode",
                },
            ),
            "audio-transcode",
        )

    def test_empty_capabilities_mean_no_direct_support(self):
        source = {
            "container": "mp4",
            "videoCodec": "h264",
            "audioCodec": "aac",
        }
        self.assertFalse(
            PlaybackManager._direct(
                source,
                {"containers": [], "videoCodecs": [], "audioCodecs": []},
            )
        )

    def test_omitted_capabilities_use_defaults(self):
        source = {
            "container": "mp4",
            "videoCodec": "H264",
            "audioCodec": "AAC",
        }
        self.assertTrue(PlaybackManager._direct(source, {}))

    def test_matroska_and_bitrate_are_normalized(self):
        source = {
            "container": "matroska,webm",
            "videoCodec": "h264",
            "audioCodec": "aac",
            "bitrate": 4_000_000,
        }
        profile = {
            "containers": ["mkv"],
            "videoCodecs": ["h264"],
            "audioCodecs": ["aac"],
            "maxStreamingBitrate": 2_000_000,
        }
        self.assertFalse(PlaybackManager._direct(source, profile))

    def test_codec_aliases_do_not_force_transcoding(self):
        self.assertEqual(
            PlaybackManager._playback_mode(
                {
                    "container": "matroska",
                    "videoCodec": "h265",
                    "audioCodec": "mp4a",
                },
                {
                    "containers": ["mkv"],
                    "videoCodecs": ["hevc"],
                    "audioCodecs": ["aac"],
                    "maxAudioChannels": 6,
                },
            ),
            "direct",
        )

    def test_sources_reads_media_file_id_and_media_role(self):
        manager = object.__new__(PlaybackManager)
        manager.catalog = MagicMock()
        manager.db = MagicMock()
        manager.db.execute.side_effect = [
            [
                (
                    "source-1",
                    "file-1",
                    "mp4",
                    120.0,
                    1_000_000,
                    1920,
                    1080,
                    "h264",
                    "aac",
                    json.dumps({"streams": []}),
                )
            ],
            [],
        ]

        sources = manager.sources("user-1", "entity-1")

        self.assertEqual(sources[0]["mediaFileId"], "file-1")
        media_query = manager.db.execute.call_args_list[0].args[0]
        self.assertIn(
            "role IN ('media','subtitle','lyrics')",
            manager.db.execute.call_args_list[1].args[0],
        )
        self.assertIn("media_sources", media_query)

    def test_sources_add_descriptor_to_sidecar_title(self):
        manager = object.__new__(PlaybackManager)
        manager.catalog = MagicMock()
        manager.db = MagicMock()
        manager.db.execute.side_effect = [
            [
                (
                    "source-1",
                    "file-1",
                    "mp4",
                    120.0,
                    1_000_000,
                    1920,
                    1080,
                    "h264",
                    "aac",
                    json.dumps({"streams": []}),
                )
            ],
            [
                (
                    "file-1",
                    "5 Centimeters per Second/5 Centimeters per Second.mkv",
                    None,
                    "media",
                ),
                (
                    "file-2",
                    "5 Centimeters per Second/5 Centimeters per Second.AI 音声認識.ja.srt",
                    "ja",
                    "subtitle",
                ),
                (
                    "file-3",
                    "5 Centimeters per Second/5 Centimeters per Second.ja.srt",
                    "ja",
                    "subtitle",
                ),
            ],
        ]

        streams = manager.sources("user-1", "entity-1")[0]["streams"]

        self.assertEqual(
            [stream["tags"]["title"] for stream in streams],
            ["AI 音声認識 - Japanese (日本語)", "Japanese (日本語)"],
        )

    def test_sources_do_not_attach_sidecars_from_another_media_file(self):
        manager = object.__new__(PlaybackManager)
        manager.catalog = MagicMock()
        manager.db = MagicMock()
        manager.db.execute.side_effect = [
            [
                (
                    "source-1",
                    "file-1",
                    "mp4",
                    120.0,
                    1_000_000,
                    1920,
                    1080,
                    "h264",
                    "aac",
                    json.dumps({"streams": []}),
                ),
                (
                    "source-2",
                    "file-2",
                    "mp4",
                    120.0,
                    1_000_000,
                    1920,
                    1080,
                    "h264",
                    "aac",
                    json.dumps({"streams": []}),
                ),
            ],
            [
                ("file-1", "Show/Episode.mkv", None, "media"),
                ("file-2", "Show/Episode.alt.mkv", None, "media"),
                ("subtitle-1", "Show/Episode.en.srt", "en", "subtitle"),
                ("subtitle-2", "Show/Episode.alt.ja.srt", "ja", "subtitle"),
            ],
        ]

        sources = manager.sources("user-1", "entity-1")

        self.assertEqual(
            [stream["fileId"] for stream in sources[0]["streams"]], ["subtitle-1"]
        )
        self.assertEqual(
            [stream["fileId"] for stream in sources[1]["streams"]], ["subtitle-2"]
        )

    @patch("app.playback.issue_ticket", return_value="ticket")
    def test_negotiate_returns_readiness_error_when_no_source(self, _ticket):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(return_value=[])

        with self.assertRaises(Exception) as context:
            manager.negotiate("user-1", "entity-1", {})

        error = context.exception
        self.assertEqual(error.status_code, 409)
        self.assertEqual(error.detail["code"], "MEDIA_NOT_READY")

    def test_source_metadata_uses_the_default_source_without_starting_playback(self):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(
            return_value=[
                {
                    "id": "source-1",
                    "mediaFileId": "file-1",
                    "container": "mkv",
                    "streams": [
                        {
                            "index": 1,
                            "codec_type": "audio",
                            "tags": {"language": "en"},
                        }
                    ],
                    "path": "C:/private/movie.mkv",
                }
            ]
        )

        source = manager.source_metadata("user-1", "entity-1")

        self.assertEqual(
            source,
            {
                "id": "source-1",
                "streams": [
                    {"index": 1, "codec_type": "audio", "tags": {"language": "en"}}
                ],
            },
        )
        manager.sources.assert_called_once_with("user-1", "entity-1")

    def test_detail_source_reads_current_sidecars_without_probing(self):
        manager = object.__new__(PlaybackManager)
        manager.db = MagicMock()
        manager.probe_entity = MagicMock()
        files = [("f", "Film.mkv", None, "media")]
        payload = {
            "streams": [
                {"index": 0, "codec_type": "video"},
                {
                    "index": 2,
                    "codec_type": "audio",
                    "tags": {"language": "eng", "private": "x"},
                },
            ]
        }
        rows = [("src", "f", *([None] * 7), json.dumps(payload))]
        manager.db.execute.side_effect = [[], rows, files, rows, files]
        self.assertIsNone(manager.stored_detail_source("item"))
        source = manager.stored_detail_source("item")
        self.assertEqual(source["id"], "src")
        self.assertEqual([s["index"] for s in source["streams"]], [2])
        self.assertNotIn("private", source["streams"][0]["tags"])
        files.append(("sub", "Film.en.srt", "en", "subtitle"))
        updated = manager.stored_detail_source("item")
        self.assertEqual(updated["streams"][1]["fileId"], "sub")
        manager.probe_entity.assert_not_called()

    def test_source_metadata_reports_unready_media(self):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(return_value=[])

        with self.assertRaises(HTTPException) as context:
            manager.source_metadata("user-1", "entity-1")

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(context.exception.detail["code"], "MEDIA_NOT_READY")

    @patch("app.playback.issue_ticket", return_value="renewed-ticket")
    def test_refresh_access_renews_a_direct_source_without_creating_a_session(
        self, ticket_issuer
    ):
        manager = object.__new__(PlaybackManager)
        manager.catalog = MagicMock()
        manager.db = MagicMock()
        manager.db.execute.return_value = [(1,)]

        result = manager.refresh_access(
            "user-1", "entity-1", "source-1", None, "auth-session-1"
        )

        self.assertEqual(result["ticket"], "renewed-ticket")
        self.assertEqual(result["expiresIn"], 15 * 60)
        ticket_issuer.assert_called_once_with(
            "user-1",
            "resource",
            15 * 60,
            entity="entity-1",
            sessionId="auth-session-1",
        )
        manager.catalog.require_entity.assert_called_once_with("user-1", "entity-1")

    @patch("app.playback.issue_ticket", return_value="renewed-ticket")
    def test_refresh_access_validates_the_hls_session_source(self, ticket_issuer):
        manager = object.__new__(PlaybackManager)
        manager.catalog = MagicMock()
        manager.db = MagicMock()
        manager.db.execute.return_value = [("source-1", "ready")]

        result = manager.refresh_access(
            "user-1", "entity-1", "source-1", "session-1", "auth-session-1"
        )

        self.assertEqual(result["ticket"], "renewed-ticket")
        self.assertIn("playback_sessions", manager.db.execute.call_args.args[0])
        ticket_issuer.assert_called_once()

    @patch("app.playback.issue_ticket")
    def test_refresh_access_extends_a_lease_without_issuing_a_ticket(
        self, ticket_issuer
    ):
        manager = object.__new__(PlaybackManager)
        manager.catalog = MagicMock()
        manager.db = MagicMock()
        manager.db.execute.return_value = [("source-1", "ready")]
        manager.access_leases = MagicMock()
        manager.access_leases.renew.return_value = "2026-09-28T15:15:00+00:00"

        result = manager.refresh_access(
            "user-1",
            "entity-1",
            "source-1",
            "session-1",
            "auth-session-1",
            "lease-v1",
            "pl1_opaque",
        )

        self.assertEqual(
            result,
            {
                "playbackAccessMode": "lease-v1",
                "expiresIn": 15 * 60,
                "expiresAt": "2026-09-28T15:15:00+00:00",
            },
        )
        manager.access_leases.renew.assert_called_once_with(
            "pl1_opaque",
            user_id="user-1",
            auth_session_id="auth-session-1",
            entity_id="entity-1",
            source_id="source-1",
            playback_session_id="session-1",
        )
        ticket_issuer.assert_not_called()

    def test_playback_recovery_timeouts_allow_slow_live_workers(self):
        self.assertEqual(PlaybackManager._startup_timeout_seconds, 30.0)
        self.assertEqual(PlaybackManager._segment_wait_timeout_seconds, 45.0)

    @patch("app.playback.issue_ticket", return_value="ticket")
    def test_negotiate_selects_requested_source(self, _ticket):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(
            return_value=[
                {
                    "id": "source-1",
                    "mediaFileId": "file-1",
                    "container": "mp4",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                },
                {
                    "id": "source-2",
                    "mediaFileId": "file-2",
                    "container": "webm",
                    "videoCodec": "vp9",
                    "audioCodec": "opus",
                },
            ]
        )
        manager._transcode = MagicMock(
            return_value={"mode": "remux", "url": "playlist"}
        )

        result = manager.negotiate(
            "user-1",
            "entity-1",
            {
                "sourceId": "source-2",
                "containers": ["mp4"],
                "videoCodecs": ["h264"],
                "audioCodecs": ["aac"],
            },
        )

        self.assertEqual(result["sourceId"], "source-2")
        self.assertEqual(manager._transcode.call_args.args[2]["id"], "source-2")

    @patch("app.playback.issue_ticket")
    def test_negotiate_lease_v1_returns_a_stable_opaque_access_handle(self, ticket):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(
            return_value=[
                {
                    "id": "source-1",
                    "mediaFileId": "file-1",
                    "container": "mp4",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                    "durationSeconds": 300.0,
                }
            ]
        )
        manager._playback_mode = MagicMock(return_value="direct")
        manager._stream_for_profile = MagicMock(return_value={})
        manager._register_viewer = MagicMock(return_value=None)
        manager.access_leases = MagicMock()
        manager.access_leases.new_token.return_value = "pl1_opaque"

        result = manager.negotiate(
            "user-1",
            "entity-1",
            {"playbackAccessMode": "lease-v1"},
            "auth-session-1",
        )

        self.assertEqual(result["playbackAccessMode"], "lease-v1")
        self.assertEqual(result["playbackLeaseToken"], "pl1_opaque")
        self.assertIn("access=pl1_opaque", result["url"])
        manager.access_leases.create.assert_called_once_with(
            "pl1_opaque", "user-1", "auth-session-1", "entity-1", "source-1"
        )
        ticket.assert_not_called()

    @patch("app.playback.issue_ticket")
    def test_negotiate_hls_lease_is_bound_to_its_transcode_session(self, ticket):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(
            return_value=[
                {
                    "id": "source-1",
                    "mediaFileId": "file-1",
                    "container": "mp4",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                    "durationSeconds": 300.0,
                }
            ]
        )
        manager._playback_mode = MagicMock(return_value="video-transcode")
        manager._stream_for_profile = MagicMock(return_value={})

        def transcode(_user_id, _entity_id, _source, access, _profile, _start, _mode):
            return {
                "mode": "video-transcode",
                "url": f"/api/playback/sessions/worker-1/master.m3u8?access={access}",
                "sessionId": "worker-1",
                "sessionState": "ready",
            }

        manager._transcode = MagicMock(side_effect=transcode)
        manager._register_viewer = MagicMock(return_value=None)
        manager.access_leases = MagicMock()
        manager.access_leases.new_token.return_value = "pl1_hls"

        result = manager.negotiate(
            "user-1",
            "entity-1",
            {"playbackAccessMode": "lease-v1"},
            "auth-session-1",
        )

        self.assertEqual(result["playbackLeaseToken"], "pl1_hls")
        self.assertIn("access=pl1_hls", result["url"])
        self.assertEqual(result["sessionId"], "worker-1")
        manager.access_leases.create.assert_called_once_with(
            "pl1_hls",
            "user-1",
            "auth-session-1",
            "entity-1",
            "source-1",
            "worker-1",
        )
        ticket.assert_not_called()

    @patch("app.playback.PlaybackViewerStore")
    def test_video_viewer_control_is_negotiated_for_direct_play_and_hls(self, store):
        """Both video modes acknowledge the shared viewer capability."""
        manager = object.__new__(PlaybackManager)
        manager.db = MagicMock()
        manager.sources = MagicMock(
            return_value=[
                {
                    "id": "source-1",
                    "mediaFileId": "file-1",
                    "container": "mp4",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                    "durationSeconds": 300.0,
                }
            ]
        )
        manager._stream_for_profile = MagicMock(return_value={})
        manager._register_viewer = MagicMock(return_value="viewer-1")
        manager.access_leases = MagicMock()
        manager.access_leases.new_token.return_value = "pl1_opaque"
        manager._transcode = MagicMock(
            return_value={
                "mode": "video-transcode",
                "sessionState": "ready",
                "sessionId": "worker-1",
            }
        )
        for mode in ("direct", "video-transcode"):
            with self.subTest(mode=mode):
                manager._playback_mode = MagicMock(return_value=mode)
                result = manager.negotiate(
                    "user-1",
                    "entity-1",
                    {"playbackAccessMode": "lease-v1", "viewerControl": "socket-v1"},
                    "auth-session-1",
                )
                self.assertEqual(result["mode"], mode)
                self.assertEqual(result["viewerSessionId"], "viewer-1")
                self.assertEqual(result["viewerControl"], "socket-v1")
                self.assertEqual(
                    result.get("viewerTracking"), "hls-v1" if mode != "direct" else None
                )
                self.assertEqual(
                    manager.access_leases.create.call_args.kwargs.get("viewer_id"),
                    "viewer-1" if mode != "direct" else None,
                )
                store.return_value.enable_viewer_tracking.assert_called_with(
                    "viewer-1", "socket-v1"
                )
        manager._transcode.assert_called_once()

    @patch("app.playback.issue_ticket", return_value="ticket")
    def test_direct_only_does_not_start_transcoding(self, _ticket):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(
            return_value=[
                {
                    "id": "source-1",
                    "mediaFileId": "file-1",
                    "container": "mkv",
                    "videoCodec": "hevc",
                    "audioCodec": "ac3",
                }
            ]
        )
        manager._transcode = MagicMock()

        with self.assertRaises(Exception) as context:
            manager.negotiate(
                "user-1",
                "entity-1",
                {
                    "directPlayOnly": True,
                    "containers": ["mp4"],
                    "videoCodecs": ["h264"],
                    "audioCodecs": ["aac"],
                },
            )

        self.assertEqual(context.exception.status_code, 409)
        manager._transcode.assert_not_called()

    @patch("app.playback.issue_ticket", return_value="ticket")
    def test_direct_play_does_not_create_a_session(self, _ticket):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(
            return_value=[
                {
                    "id": "source-1",
                    "mediaFileId": "file-1",
                    "container": "mp4",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                }
            ]
        )
        manager._transcode = MagicMock()

        result = manager.negotiate(
            "user-1",
            "entity-1",
            {
                "containers": ["mp4"],
                "videoCodecs": ["h264"],
                "audioCodecs": ["aac"],
                "startPositionSeconds": 42,
            },
        )

        self.assertEqual(result["mode"], "direct")
        self.assertEqual(result["startPositionSeconds"], 42.0)
        self.assertIsNone(result.get("sessionId"))
        manager._transcode.assert_not_called()

    @patch("app.playback.ffmpeg_path", return_value=None)
    def test_forced_transcoding_requires_ffmpeg(self, _ffmpeg):
        manager = object.__new__(PlaybackManager)
        manager.sources = MagicMock(
            return_value=[
                {
                    "id": "source-1",
                    "mediaFileId": "file-1",
                    "container": "mp4",
                    "videoCodec": "h264",
                    "audioCodec": "aac",
                }
            ]
        )

        with self.assertRaises(Exception) as context:
            manager.negotiate("user-1", "entity-1", {"forceTranscoding": True})

        self.assertEqual(context.exception.status_code, 503)

    @patch("app.playback.ffmpeg_path", return_value="ffmpeg")
    def test_reuses_active_matching_transcode_session(self, _ffmpeg):
        manager = object.__new__(PlaybackManager)
        process = MagicMock()
        process.poll.return_value = None
        source = {"id": "source-1", "mediaFileId": "file-1"}
        profile = {"maxStreamingBitrate": 2_000_000}
        session_id = "session-1"
        output = Path(tempfile.mkdtemp())
        (output / "master.m3u8").write_text(
            "#EXTM3U\n#EXT-X-TARGETDURATION:4\nsegment-000000.ts\n",
            encoding="utf-8",
        )
        (output / "segment-000000.ts").write_bytes(b"segment")
        manager.db = MagicMock()
        manager.db.execute.return_value = [(str(output), "ready")]
        key = PlaybackManager._transcode_key("user-1", "entity-1", source, profile)
        previous_processes = PlaybackManager._processes
        previous_users = PlaybackManager._users
        previous_keys = PlaybackManager._session_keys
        try:
            PlaybackManager._processes = {session_id: process}
            PlaybackManager._users = {"user-1": {session_id}}
            PlaybackManager._session_keys = {session_id: key}

            result = manager._transcode("user-1", "entity-1", source, "ticket", profile)

            self.assertEqual(result["sessionId"], session_id)
            self.assertEqual(result["mode"], "video-transcode")
        finally:
            PlaybackManager._processes = previous_processes
            PlaybackManager._users = previous_users
            PlaybackManager._session_keys = previous_keys
