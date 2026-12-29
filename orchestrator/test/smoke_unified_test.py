import contextlib
import importlib.util
import io
import json
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "smoke_unified", ROOT / "scripts/smoke-unified.py"
)
smoke_unified = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke_unified)


class SmokeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def respond(self):
        path = self.path
        cookie = self.headers.get("Cookie", "")
        self.server.observed[path] = cookie
        responses = {
            "/health/ready": {"status": "ok"},
            "/runtime-config.js": "window.location.origin",
            "/api/config": {"apiVersion": 2, "catalog": True, "playback": True},
            "/api/config/public-web-url": {"publicWebUrl": "http://localhost"},
            "/api/setup/status": {"claimRequired": True},
            "/api/admin/libraries": [{"id": "fixture"}],
            "/api/admin/invites": {"token": "fixture"},
            "/api/offline/capabilities": {"contractVersion": "offline-v1"},
        }
        stop = path in ("/api/admin/metadata/providers/netease", "/api/admin/settings")
        self.send_response(418 if stop else 200)
        if path == "/api/setup/claim":
            self.send_header("Set-Cookie", "session=owner; Path=/")
        elif path in ("/api/user/register", "/api/auth/browser-login"):
            self.send_header("Set-Cookie", "session=viewer; Path=/")
        self.end_headers()
        value = responses.get(path, {})
        self.wfile.write(
            value.encode() if isinstance(value, str) else json.dumps(value).encode()
        )

    do_GET = do_POST = do_PUT = do_PATCH = respond


class UnifiedSmokeSessionTest(unittest.TestCase):
    def test_viewer_registration_preserves_owner_for_admin_checks(self):
        for previous in (None, "previous-image"):
            with self.subTest(previous=previous):
                server = ThreadingHTTPServer(("127.0.0.1", 0), SmokeHandler)
                server.observed = {}
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()

                def compose_output(command, server=server, **_kwargs):
                    if "up" in command:
                        (Path(temp) / "metadata/.zenstream-setup-code").write_text(
                            "fixture"
                        )
                    if command[-3:] == ["config", "--format", "json"]:
                        return json.dumps(
                            {
                                "services": {
                                    "player": {},
                                    "orchestrator": {
                                        "volumes": [
                                            {
                                                "target": "/media",
                                                "read_only": True,
                                                "bind": {"create_host_path": False},
                                            },
                                            {
                                                "target": "/app/sqlite",
                                                "bind": {"create_host_path": False},
                                            },
                                        ]
                                    },
                                }
                            }
                        )
                    if command[-3:] == ["port", "gateway", "8080"]:
                        return f"127.0.0.1:{server.server_port}"
                    return ""

                args = SimpleNamespace(
                    release=True,
                    images=None,
                    previous_api=previous,
                    web=Path("."),
                    desktop=None,
                    browser=False,
                )
                try:
                    with (
                        TemporaryDirectory() as temp,
                        patch.object(
                            smoke_unified.subprocess,
                            "check_output",
                            side_effect=compose_output,
                        ),
                        contextlib.redirect_stdout(io.StringIO()),
                        self.assertRaises(urllib.error.HTTPError) as failure,
                    ):
                        smoke_unified.smoke(args, Path(temp))
                    self.assertEqual(failure.exception.code, 418)
                    failure.exception.close()
                    self.assertEqual(
                        server.observed["/api/offline/capabilities"], "session=viewer"
                    )
                    admin = (
                        "/api/admin/settings"
                        if previous
                        else "/api/admin/metadata/providers/netease"
                    )
                    self.assertEqual(server.observed[admin], "session=owner")
                finally:
                    server.shutdown()
                    thread.join()
                    server.server_close()
