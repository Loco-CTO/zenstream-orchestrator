import asyncio
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from api.zenstream import client_routes
from app import foreground
from app.database import DatabaseHandler
from app.playback import PlaybackManager, _iso
from fastapi import FastAPI, HTTPException


class HlsWaitLaneTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = DatabaseHandler("sqlite", {}, str(self.root / "catalog.db"))
        self.stack.callback(self.db.close)
        self.db.execute(
            "CREATE TABLE playback_sessions(id TEXT PRIMARY KEY,user_id TEXT,"
            "source_id TEXT,state TEXT,output_directory TEXT,created_at TEXT,"
            "expires_at TEXT,process_id INTEGER,last_accessed_at TEXT,"
            "seek_generation INTEGER,completed_at TEXT,failure_code TEXT,"
            "failure_detail TEXT,requested_start_seconds REAL,actual_start_seconds REAL)"
        )
        self.manager = object.__new__(PlaybackManager)
        self.manager.db = self.db
        self.manager._session_specs = {}
        self.manager._session_workers = {}
        self.manager._processes = {}
        self.manager._session_locks = {}
        self.manager._session_lock = lambda session_id: (
            self.manager._session_locks.setdefault(session_id, threading.RLock())
        )
        self.manager._start_worker_locked = MagicMock(
            side_effect=AssertionError("fixture should not start FFmpeg")
        )
        self.worker = self._session("waiting")
        self._session("other")
        self._stage(1)
        ready_file = self.worker.parent / "segment-000000.ts"
        ready_file.write_bytes(b"already published")
        self._session("ready")
        self._session("expired", expires_at="2000-01-01T00:00:00+00:00")

        self.entered = threading.Event()
        self.release = threading.Event()
        original_publish = self.manager._publish_worker_segments

        def gated_publish(session_id):
            if session_id == "waiting":
                self.entered.set()
                if not self.release.wait(5):
                    raise AssertionError("test did not release the HLS publisher")
            return original_publish(session_id)

        self.manager._publish_worker_segments = MagicMock(side_effect=gated_publish)
        for lane, name in (
            ("control", "_control_executor"),
            ("hls-wait", "_hls_wait_executor"),
        ):
            executor = self.stack.enter_context(ThreadPoolExecutor(max_workers=1))
            self.stack.enter_context(
                patch.object(foreground, name, executor, create=True)
            )
            self.stack.enter_context(
                patch.dict(
                    foreground._lane_slots, {lane: threading.BoundedSemaphore(1)}
                )
            )

        def authenticate(request, kind):
            self.assertEqual(kind, "resource")
            user = request.headers.get("x-fixture-user")
            if not user:
                raise HTTPException(401, "fixture credentials required")
            return {"id": user}

        direct = self.root / "direct.mp4"
        direct.write_bytes(b"0123456789")
        for name, obj in (
            ("media", self.manager),
            ("account_from_access", authenticate),
            ("_direct_path_and_metadata", lambda *_: (direct, 10, "video/mp4")),
        ):
            self.stack.enter_context(patch.object(client_routes, name, obj))
        app = FastAPI()
        app.include_router(client_routes.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"x-fixture-user": "owner"},
        )
        self.addAsyncCleanup(self.client.aclose)

    def _session(self, session_id, *, expires_at="2999-01-01T00:00:00+00:00"):
        output = self.root / session_id
        output.mkdir()
        worker_dir = output / "worker-000001"
        worker_dir.mkdir()
        PlaybackManager._write_public_playlist(output, 20)
        self.db.execute(
            "INSERT INTO playback_sessions(id,user_id,source_id,state,output_directory,"
            "created_at,expires_at,last_accessed_at,seek_generation) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                "owner",
                "source",
                "ready",
                str(output),
                _iso(),
                expires_at,
                _iso(),
                1,
            ),
        )
        process = MagicMock()
        process.poll.return_value = None
        self.manager._session_specs[session_id] = {"output": output, "user_id": "owner"}
        self.manager._session_workers[session_id] = {
            "worker_dir": worker_dir,
            "generation": 1,
            "start_index": 0,
            "process": process,
        }
        return worker_dir

    def _stage(self, index):
        filename = f"segment-{index:06d}.ts"
        (self.worker / filename).write_bytes(f"segment {index}".encode())
        with (self.worker / "worker.m3u8").open("a", encoding="utf-8") as playlist:
            playlist.write(f"{filename}\n")

    async def test_missing_segment_wait_does_not_hold_control_and_retains_cancelled_slot(
        self,
    ):
        base = "/api/playback/sessions"
        first = asyncio.create_task(
            self.client.get(f"{base}/waiting/segment-000001.ts")
        )
        try:
            self.assertTrue(await asyncio.to_thread(self.entered.wait, 2))
            warm = await self.client.get(f"{base}/waiting/segment-000000.ts")
            self.assertEqual(warm.status_code, 200)
            self.assertEqual(warm.content, b"already published")
            playlist = await self.client.get(f"{base}/waiting/master.m3u8")
            self.assertEqual(playlist.status_code, 200)
            status = await self.client.get(f"{base}/waiting")
            self.assertEqual(status.status_code, 200)
            self.assertEqual(status.json()["sessionState"], "ready")
            direct = await self.client.get(
                "/api/playback/items/item/stream", headers={"Range": "bytes=2-4"}
            )
            self.assertEqual((direct.status_code, direct.content), (206, b"234"))
            stopped = await self.client.delete(f"{base}/other")
            self.assertEqual(stopped.json()["sessionState"], "stopping")
            for session_id, user, expected in (
                ("waiting", "", 401),
                ("waiting", "different-owner", 404),
                ("expired", "owner", 404),
                ("other", "owner", 404),
            ):
                denied = await self.client.get(
                    f"{base}/{session_id}/segment-000002.ts",
                    headers={"x-fixture-user": user},
                )
                self.assertEqual(denied.status_code, expected)
            self.assertFalse((self.root / "expired").exists())
            self.assertFalse(first.done())

            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertEqual(foreground.metrics()["hls-wait"]["active"], 1)
            full = await self.client.get(f"{base}/waiting/segment-000002.ts")
            self.assertEqual(full.status_code, 503)
            self.assertEqual(full.headers["Retry-After"], "1")
        finally:
            self.release.set()
            await asyncio.gather(first, return_exceptions=True)
            await foreground.wait_for_shutdown(timeout=2)

        published = await self.client.get(f"{base}/waiting/segment-000001.ts")
        self.assertEqual(
            (published.status_code, published.content), (200, b"segment 1")
        )
        self._stage(2)
        second = await self.client.get(f"{base}/waiting/segment-000002.ts")
        self.assertEqual((second.status_code, second.content), (200, b"segment 2"))
        self.manager._start_worker_locked.assert_not_called()

    async def test_queued_missing_segment_is_rechecked_before_the_wait_starts(self):
        base = "/api/playback/sessions"
        lane = {"hls-wait": threading.BoundedSemaphore(2)}
        with patch.dict(foreground._lane_slots, lane):
            first = asyncio.create_task(
                self.client.get(f"{base}/waiting/segment-000001.ts")
            )
            second = None
            try:
                self.assertTrue(await asyncio.to_thread(self.entered.wait, 2))
                second = asyncio.create_task(
                    self.client.get(f"{base}/ready/segment-000001.ts")
                )
                async with asyncio.timeout(2):
                    while not foreground.metrics()["hls-wait"]["queue_depth"]:
                        await asyncio.sleep(0.01)
                self.assertEqual(
                    (await self.client.delete(f"{base}/ready")).status_code, 200
                )
                self.release.set()
                self.assertEqual((await first).status_code, 200)
                self.assertEqual((await second).status_code, 404)
            finally:
                self.release.set()
                await asyncio.gather(
                    *(task for task in (first, second) if task is not None),
                    return_exceptions=True,
                )
        self.manager._publish_worker_segments.assert_called_once_with("waiting")
        self.manager._start_worker_locked.assert_not_called()
