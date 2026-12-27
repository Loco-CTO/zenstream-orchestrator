import json
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from api.zenstream import application_routes, client_routes
from app.database import DatabaseHandler
from app.models.playback_viewer import PlaybackViewerStore, _iso, _now
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


class PlaybackViewerStoreTest(unittest.TestCase):
    def setUp(self):
        self.db = DatabaseHandler("sqlite", {}, ":memory:")
        for statement in (
            "CREATE TABLE users(id TEXT PRIMARY KEY,username TEXT)",
            "CREATE TABLE user_sessions(id TEXT PRIMARY KEY,user_id TEXT,token_hash TEXT,expires_at TEXT,created_at TEXT,last_seen_at TEXT,device_id TEXT)",
            "CREATE TABLE user_devices(id TEXT PRIMARY KEY,user_id TEXT,device_key TEXT,device_type TEXT,browser TEXT,operating_system TEXT,device_name TEXT,client_name TEXT,client_version TEXT,ip_address TEXT,first_seen_at TEXT,last_seen_at TEXT)",
            "CREATE TABLE library_entities(id TEXT PRIMARY KEY,entity_type TEXT,relative_path TEXT,season_number INTEGER,episode_number INTEGER)",
            "CREATE TABLE media_sources(id TEXT PRIMARY KEY,container TEXT,bitrate INTEGER,width INTEGER,height INTEGER,video_codec TEXT,audio_codec TEXT,probe_payload TEXT)",
            "CREATE TABLE playback_sessions(id TEXT PRIMARY KEY,state TEXT,process_id INTEGER,user_id TEXT,last_accessed_at TEXT)",
            "CREATE TABLE playback_viewer_sessions(id TEXT PRIMARY KEY,user_id TEXT,auth_session_id TEXT,device_id TEXT,entity_id TEXT,source_id TEXT,worker_session_id TEXT,mode TEXT,state TEXT,engine TEXT,position_seconds REAL,duration_seconds REAL,paused INTEGER,created_at TEXT,last_heartbeat_at TEXT,ended_at TEXT,requested_bitrate INTEGER,audio_stream_id TEXT,requested_mode TEXT,tracking_mode TEXT)",
            "CREATE TABLE playback_viewer_commands(id TEXT PRIMARY KEY,viewer_session_id TEXT,action TEXT,state TEXT,issued_at TEXT,expires_at TEXT,delivered_at TEXT,acknowledged_at TEXT,error TEXT)",
        ):
            self.db.execute(statement)
        self.db.execute("INSERT INTO users VALUES('user-1','viewer')")
        self.db.execute(
            "INSERT INTO user_sessions VALUES('auth-1','user-1','hash','2099','now','now',NULL)"
        )
        self.db.execute(
            "INSERT INTO library_entities VALUES('entity-1','episode','Show/episode.mkv',2,4)"
        )
        self.db.execute(
            "INSERT INTO media_sources VALUES('source-1','mkv',1000000,1920,1080,'hevc','aac',?)",
            (
                json.dumps(
                    {
                        "streams": [
                            {
                                "index": 1,
                                "codec_type": "audio",
                                "codec_name": "aac",
                                "channels": 2,
                            }
                        ]
                    }
                ),
            ),
        )
        self.store = PlaybackViewerStore(self.db)

    def tearDown(self):
        self.db.close()

    def test_existing_desktop_reconnect_updates_only_its_attached_device(self):
        browser = {
            "deviceId": "desktop-partition",
            "deviceType": "browser",
            "browser": "Chrome",
            "operatingSystem": "Windows",
            "deviceName": "Chrome on Windows",
            "clientName": "ZenStream Web",
            "clientVersion": "1.13.0-rc.2",
        }
        original = self.store.ensure_device("user-1", browser, auth_session_id="auth-1")
        web = self.store.ensure_device(
            "user-1", {**browser, "deviceId": "real-browser"}
        )
        android = self.store.ensure_device(
            "user-1",
            {
                "deviceId": "android-phone",
                "deviceType": "mobile",
                "clientName": "ZenStream Android",
                "deviceName": "Phone",
                "operatingSystem": "Android",
            },
        )
        native = {
            "deviceId": "desktop-partition",
            "deviceType": "desktop",
            "operatingSystem": "Windows",
            "clientName": "ZenStream Desktop",
            "clientVersion": "1.13.0-rc.4",
        }
        self.store.update_session_device(
            "user-1", "auth-1", {**native, "deviceId": "real-browser"}, None
        )
        self.store.update_session_device("user-1", "auth-1", native, None)
        self.assertEqual(self.store.ensure_device("user-1", browser), original)
        viewer = self.store.create_viewer(
            "user-1", "auth-1", "entity-1", "source-1", "direct", {}
        )
        devices = {
            device["id"]: device for device in self.store.list_devices()["devices"]
        }
        self.assertEqual(set(devices), {original, web, android})
        self.assertEqual(devices[original]["name"], "ZenStream Desktop")
        self.assertEqual(devices[original]["type"], "desktop")
        self.assertEqual(devices[original]["clientVersion"], "1.13.0-rc.4")
        self.assertIsNone(devices[original]["browser"])
        self.assertEqual(devices[original]["nowPlaying"]["viewerSessionId"], viewer)
        self.assertEqual(devices[web]["browser"], "Chrome")
        self.assertEqual(devices[android]["clientName"], "ZenStream Android")
        self.assertEqual(self.store.get_session(viewer)["device"]["id"], original)

    def test_first_device_report_attaches_unlinked_session_once(self):
        device = {"deviceId": "desktop", "clientName": "ZenStream Desktop"}
        for _ in range(2):
            self.store.update_session_device("user-1", "auth-1", device, None)
        devices = self.store.list_devices()["devices"]
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["clientName"], "ZenStream Desktop")
        attached = self.db.read_execute(
            "SELECT device_id FROM user_sessions WHERE id='auth-1'"
        )
        self.assertEqual(attached, [(devices[0]["id"],)])

    def test_direct_viewer_commands_and_diagnostics(self):
        viewer_id = self.store.create_viewer(
            "user-1",
            "auth-1",
            "entity-1",
            "source-1",
            "direct",
            {
                "engine": "web",
                "device": {
                    "deviceId": "browser-1",
                    "deviceType": "browser",
                    "browser": "Chrome",
                    "operatingSystem": "Windows",
                    "clientName": "ZenStream Web",
                    "clientVersion": "v1",
                },
                "startPositionSeconds": 42,
                "durationSeconds": 120,
                "maxStreamingBitrate": 1_000_000,
                "audioStreamId": 1,
            },
        )
        self.assertIsNotNone(viewer_id)
        summary = self.store.list_sessions()
        self.assertEqual(summary["sessions"][0]["item"]["subtitle"], "S02 · E04")
        command = self.store.issue_command(viewer_id, "pause")
        self.assertEqual(command["state"], "pending")
        heartbeat = self.store.heartbeat(
            "user-1",
            "auth-1",
            viewer_id,
            {"positionSeconds": 43, "paused": False},
        )
        self.assertEqual(heartbeat["commands"][0]["action"], "pause")
        self.store.heartbeat(
            "user-1",
            "auth-1",
            viewer_id,
            {
                "positionSeconds": 44,
                "paused": True,
                "commandAcks": [{"id": command["id"], "success": True}],
            },
        )
        detail = self.store.get_session(viewer_id)
        self.assertEqual(detail["diagnostics"]["container"], "mkv")
        self.assertEqual(detail["diagnostics"]["sourceBitrate"], 1_000_000)
        self.assertEqual(detail["diagnostics"]["audioChannels"], 2)
        stop = self.store.issue_command(viewer_id, "stop")
        self.store.heartbeat(
            "user-1", "auth-1", viewer_id, {"positionSeconds": 44, "paused": True}
        )
        self.store.end_viewer("user-1", "auth-1", viewer_id)
        self.assertEqual(
            self.db.read_execute(
                "SELECT state FROM playback_viewer_commands WHERE id=?", (stop["id"],)
            )[0][0],
            "acknowledged",
        )

    def _hls_viewer(self, device_id, tracking_mode="hls-v1"):
        viewer_id = self.store.create_viewer(
            "user-1",
            "auth-1",
            "entity-1",
            "source-1",
            "video-transcode",
            {"device": {"deviceId": device_id}, "startPositionSeconds": 47},
            "worker-1",
        )
        self.store.enable_viewer_tracking(viewer_id, tracking_mode)
        return viewer_id

    def test_segment_touches_only_one_viewer_without_overwriting_playhead(self):
        first = self._hls_viewer("device-a")
        second = self._hls_viewer("device-b", "socket-v1")
        before = _iso(_now() - timedelta(seconds=25))
        self.db.execute(
            "UPDATE playback_viewer_sessions SET last_heartbeat_at=?", (before,)
        )
        self.store.touch_stream("user-1", first, "wrong-worker")
        self.store.touch_stream("wrong-user", first, "worker-1")
        self.store.touch_stream("user-1", second, "worker-1")
        rows = {
            key: (last_activity, position, state)
            for key, last_activity, position, state in self.db.read_execute(
                "SELECT id,last_heartbeat_at,position_seconds,state FROM playback_viewer_sessions"
            )
        }
        self.assertEqual(rows[first], (before, 47, "active"))
        self.assertGreater(rows[second][0], before)
        self.assertEqual(rows[second][1:], (47, "active"))

    def test_hls_control_preserves_paused_viewer_and_pushes_commands(self):
        """Legacy and current HLS clients receive controls while paused."""
        for mode in ("hls-v1", "socket-v1"):
            with self.subTest(mode=mode):
                self._assert_paused_viewer_receives_commands(
                    self._hls_viewer(f"device-{mode}", mode),
                    "worker-1",
                    legacy=mode == "hls-v1",
                )

    def test_direct_control_preserves_paused_viewer_and_pushes_commands(self):
        """Direct Play viewers receive controls without a worker."""
        viewer_id = self.store.create_viewer(
            "user-1", "auth-1", "entity-1", "source-1", "direct", {}
        )
        self.store.enable_viewer_tracking(viewer_id, "socket-v1")
        self._assert_paused_viewer_receives_commands(viewer_id, None)

    def _assert_paused_viewer_receives_commands(
        self, viewer_id, worker_id, *, legacy=False
    ):
        """Verify authorization, pause/resume commands, and playhead updates."""
        before = _iso(_now() - timedelta(seconds=30))
        if worker_id is not None:
            self.db.execute(
                "INSERT OR REPLACE INTO playback_sessions(id,state,user_id,last_accessed_at) VALUES(?,'ready','user-1',?)",
                (worker_id, before),
            )
        self.db.execute(
            "UPDATE playback_viewer_sessions SET paused=1,last_heartbeat_at=? WHERE id=?",
            (before, viewer_id),
        )

        app = FastAPI()
        app.include_router(client_routes.router)
        app.include_router(application_routes.router)

        def update_state(user_id, session_id, requested_id, payload, *, socket_control):
            return self.store.heartbeat(
                user_id,
                session_id,
                requested_id,
                payload,
                socket_control=socket_control,
            )

        with (
            patch.object(
                client_routes,
                "websocket_identity",
                return_value=({"id": "user-1"}, "wrong-auth"),
            ),
            patch.object(client_routes, "Account"),
            patch.object(client_routes, "PlaybackViewerStore", return_value=self.store),
            TestClient(app) as client,
        ):
            with (
                self.assertRaises(WebSocketDisconnect) as denied,
                client.websocket_connect(
                    f"/api/ws/playback/viewers/{viewer_id}"
                ) as socket,
            ):
                socket.receive_json()
            self.assertEqual(denied.exception.code, 1008)

        with (
            patch.object(
                client_routes,
                "websocket_identity",
                return_value=({"id": "user-1"}, "auth-1"),
            ),
            patch.object(client_routes, "Account"),
            patch.object(client_routes, "PlaybackViewerStore", return_value=self.store),
            patch.object(
                client_routes, "_heartbeat_playback_viewer", side_effect=update_state
            ),
            patch.object(
                application_routes, "_admin_request_async", new_callable=AsyncMock
            ),
            patch.object(
                application_routes,
                "_issue_admin_playback_command",
                side_effect=self.store.issue_command,
            ),
            TestClient(app) as client,
            client.websocket_connect(f"/api/ws/playback/viewers/{viewer_id}") as socket,
        ):
            self.assertEqual(socket.receive_json()["type"], "ready")
            last_seen = self.db.read_execute(
                "SELECT last_heartbeat_at FROM playback_viewer_sessions WHERE id=?",
                (viewer_id,),
            )[0][0]
            if legacy:
                self.assertGreater(last_seen, before)
            else:
                self.assertEqual(last_seen, before)
            workers = self.db.read_execute(
                "SELECT last_accessed_at FROM playback_sessions"
            )
            if worker_id is None:
                self.assertEqual(workers, [])
            else:
                self.assertGreater(workers[0][0], before)
            for action, position in (("resume", 47.5), ("pause", 51.25)):
                response = client.post(
                    f"/api/admin/sessions/{viewer_id}/command", json={"action": action}
                )
                self.assertEqual(response.status_code, 200)
                command = socket.receive_json()["commands"][0]
                self.assertEqual(command["action"], action)
                socket.send_json(
                    {
                        "positionSeconds": position,
                        "paused": action == "pause",
                        "commandAcks": [{"id": command["id"], "success": True}],
                    }
                )
            # A subsequent request is served on this same connection after its acknowledgment.
            socket.send_json({})
            response = client.post(
                f"/api/admin/sessions/{viewer_id}/command", json={"action": "resume"}
            )
            self.assertEqual(
                socket.receive_json()["commands"][0]["id"], response.json()["id"]
            )
        self.assertEqual(
            self.db.read_execute(
                "SELECT position_seconds,paused FROM playback_viewer_sessions WHERE id=?",
                (viewer_id,),
            ),
            [(51.25, 1)],
        )

    def test_active_playback_recovers_after_expiry_on_either_transport(self):
        """Recovery requires fresh state, a matching session, and recent activity."""
        playing_sample = {"positionSeconds": 81, "paused": False}
        for socket_control, age in ((True, 90), (False, 90), (False, 330)):
            with self.subTest(socket=socket_control, age=age):
                viewer_id = self.store.create_viewer(
                    "user-1", "auth-1", "entity-1", "source-1", "direct", {}
                )
                self.store.enable_viewer_tracking(viewer_id, "socket-v1")
                before = _iso(_now() - timedelta(seconds=age))
                self.db.execute(
                    "UPDATE playback_viewer_sessions SET last_heartbeat_at=? WHERE id=?",
                    (before, viewer_id),
                )
                self.assertEqual(
                    self.store.get_session(viewer_id)["playback"]["state"], "expired"
                )
                with self.assertRaises(LookupError):
                    self.store.heartbeat(
                        "user-1", "other-auth", viewer_id, playing_sample
                    )
                if age > self.store.SOCKET_VIEWER_RECOVERY_SECONDS:
                    with self.assertRaises(LookupError):
                        self.store.keep_viewer_control_open(
                            "user-1", "auth-1", viewer_id
                        )
                    with self.assertRaises(LookupError):
                        self.store.heartbeat(
                            "user-1", "auth-1", viewer_id, playing_sample
                        )
                    continue
                if socket_control:
                    self.store.keep_viewer_control_open("user-1", "auth-1", viewer_id)
                    self.store.heartbeat(
                        "user-1", "auth-1", viewer_id, {}, socket_control=True
                    )
                    self.assertEqual(
                        self.store.get_session(viewer_id)["playback"]["state"],
                        "expired",
                    )
                self.store.heartbeat(
                    "user-1",
                    "auth-1",
                    viewer_id,
                    playing_sample,
                    socket_control=socket_control,
                )
                self.assertEqual(
                    self.db.read_execute(
                        "SELECT state,ended_at,position_seconds,paused FROM playback_viewer_sessions WHERE id=?",
                        (viewer_id,),
                    ),
                    [("active", None, 81, 0)],
                )
                self.db.execute(
                    "UPDATE playback_viewer_sessions SET last_heartbeat_at=? WHERE id=?",
                    (before, viewer_id),
                )
                self.assertEqual(
                    self.store.get_session(viewer_id)["playback"]["state"], "expired"
                )
                self.store.end_viewer("user-1", "auth-1", viewer_id)
                with self.assertRaises(LookupError):
                    self.store.heartbeat("user-1", "auth-1", viewer_id, playing_sample)

    def test_viewer_socket_sends_keepalive_without_media_requests(self):
        """A connected Direct Play client gets a state prompt while idle."""
        viewer_id = self.store.create_viewer(
            "user-1", "auth-1", "entity-1", "source-1", "direct", {}
        )
        self.store.enable_viewer_tracking(viewer_id, "socket-v1")
        app = FastAPI()
        app.include_router(client_routes.router)
        with (
            patch.object(
                client_routes,
                "websocket_identity",
                return_value=({"id": "user-1"}, "auth-1"),
            ),
            patch.object(client_routes, "Account"),
            patch.object(client_routes, "PlaybackViewerStore", return_value=self.store),
            patch.object(client_routes, "VIEWER_SOCKET_KEEPALIVE_SECONDS", 1),
            TestClient(app) as client,
            client.websocket_connect(f"/api/ws/playback/viewers/{viewer_id}") as socket,
        ):
            self.assertEqual(
                socket.receive_json(), {"type": "ready", "keepaliveIntervalMs": 1000}
            )
            self.assertEqual(socket.receive_json(), {"type": "ping"})

    def test_shared_worker_survives_until_last_viewer_ends(self):
        profiles = [{"device": {"deviceId": f"browser-{index}"}} for index in (1, 2)]
        viewers = [
            self.store.create_viewer(
                "user-1", "auth-1", "entity-1", "source-1", "remux", profile, "worker-1"
            )
            for profile in profiles
        ]
        first = self.store.end_viewer("user-1", "auth-1", viewers[0])
        self.assertFalse(first["stopWorker"])
        second = self.store.end_viewer("user-1", "auth-1", viewers[1])
        self.assertTrue(second["stopWorker"])

    def test_stale_viewer_expires_and_device_removal_revokes_sessions(self):
        viewer_id = self.store.create_viewer(
            "user-1",
            "auth-1",
            "entity-1",
            "source-1",
            "remux",
            {"device": {"deviceId": "browser-stale"}},
            "worker-stale",
        )
        self.db.execute(
            "UPDATE playback_viewer_sessions SET last_heartbeat_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", viewer_id),
        )
        self.assertEqual(self.store.list_sessions()["sessions"], [])

        active_viewer = self.store.create_viewer(
            "user-1",
            "auth-1",
            "entity-1",
            "source-1",
            "remux",
            {"device": {"deviceId": "browser-remove"}},
            "worker-remove",
        )
        device = next(
            value
            for value in self.store.list_devices()["devices"]
            if value["deviceKey"] == "browser-remove"
        )
        result = self.store.remove_device(device["id"])
        self.assertEqual(result["workers"], [("user-1", "worker-remove")])
        self.assertEqual(
            self.db.read_execute(
                "SELECT id FROM user_sessions WHERE device_id=?", (device["id"],)
            ),
            [],
        )
        self.assertEqual(
            self.db.read_execute(
                "SELECT id FROM playback_viewer_sessions WHERE id=? AND state='ended'",
                (active_viewer,),
            )[0][0],
            active_viewer,
        )


if __name__ == "__main__":
    unittest.main()
