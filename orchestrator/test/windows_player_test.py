import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from app.windows_player import route_player, running_player
from version import __version__


class DistributionTest(unittest.TestCase):
    def test_mismatched_web_version_fails_before_starting_node(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "player.json").write_text('{"version":"999.0.1"}')
            with (
                self.assertRaisesRegex(ValueError, "incompatible with server"),
                running_player(root, SimpleNamespace(should_exit=False), root),
            ):
                self.fail("unexpected launch")

    def test_missing_component_fails_before_starting_node(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "player.json").write_text('{"version":"' + __version__ + '"}')
            with (
                self.assertRaisesRegex(FileNotFoundError, "Missing Web component"),
                running_player(root, SimpleNamespace(should_exit=False), root),
            ):
                self.fail("unexpected launch")

    def test_api_websockets_and_legacy_assets_stay_in_process(self):
        paths = (
            "/api/playback/items/video/stream",
            "/api/auth/me",
            "/web/_next/static/dashboard.js",
            "/admin/setup/",
            "/assets/icon.png",
            "/icons/icon.png",
            "/health/ready",
        )
        calls = []

        async def backend(scope, receive, send):
            calls.append(scope["path"])

        app = route_player(backend, "http://127.0.0.1:1")
        for path in paths:
            asyncio.run(app({"type": "http", "path": path}, None, None))
        asyncio.run(app({"type": "websocket", "path": "/api/ws/catalog"}, None, None))
        self.assertEqual(calls, [*paths, "/api/ws/catalog"])
