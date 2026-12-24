"""Windows player lifecycle. Only browser routes enter the local Node process."""

import json
import os
import re
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from starlette.responses import PlainTextResponse
from version import __version__

SERVER_ROUTES = {"admin", "web", "api", "assets", "icons", "health"}
HOP = {
    b"connection",
    b"transfer-encoding",
    b"keep-alive",
    b"upgrade",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailer",
}


def compatible(version: str) -> bool:
    return version == __version__ or (
        bool(re.fullmatch(r"\d+\.\d+\.\d+", version))
        and version.rsplit(".", 1)[0] == __version__.rsplit(".", 1)[0]
    )


def route_player(backend, origin):
    async def application(scope, receive, send):
        if scope["type"] != "http" or scope["path"].split("/", 2)[1] in SERVER_ROUTES:
            await backend(scope, receive, send)
            return
        # Next serves pages and assets only. Never relay session credentials,
        # forwarded identity or untrusted absolute URLs to the renderer.
        headers = [
            (k, v)
            for k, v in scope["headers"]
            if k
            in {
                b"accept",
                b"accept-language",
                b"accept-encoding",
                b"if-none-match",
                b"if-modified-since",
                b"range",
                b"rsc",
                b"next-url",
                b"next-router-prefetch",
                b"next-router-state-tree",
                b"next-router-segment-prefetch",
            }
        ]
        url = httpx.URL(origin).copy_with(
            raw_path=scope["raw_path"]
            + (b"?" + scope["query_string"] if scope["query_string"] else b"")
        )
        started = False
        try:
            async with (
                httpx.AsyncClient(trust_env=False, timeout=60) as client,
                client.stream(scope["method"], url, headers=headers) as response,
            ):
                # Keep canonical trailing-slash redirects on the public origin.
                if "location" in response.headers:
                    target = urlsplit(response.headers["location"])
                    response.headers["location"] = (
                        "/"
                        + target.path.lstrip("/")
                        + ("?" + target.query if target.query else "")
                    )
                await send(
                    {
                        "type": "http.response.start",
                        "status": response.status_code,
                        "headers": [
                            (k.lower(), v)
                            for k, v in response.headers.raw
                            if k.lower() not in HOP | {b"set-cookie"}
                        ],
                    }
                )
                started = True
                async for chunk in response.aiter_raw():
                    await send(
                        {"type": "http.response.body", "body": chunk, "more_body": True}
                    )
                await send({"type": "http.response.body", "body": b""})
        except httpx.HTTPError:
            if started:
                raise
            await PlainTextResponse(
                "ZenStream player unavailable",
                status_code=503,
                headers={"X-Robots-Tag": "noindex"},
            )(scope, receive, send)

    return application


def _healthy(origin, version):
    try:
        data = httpx.get(
            origin + "/zenstream-web.json", trust_env=False, timeout=2
        ).json()
        return data == {"version": version, "apiVersion": 2}
    except (ValueError, httpx.HTTPError):
        return False


@contextmanager
def running_player(root: Path, server, player: Path):
    version = json.loads((player / "player.json").read_text())["version"]
    if not compatible(version):
        raise ValueError(f"Web {version} is incompatible with server {__version__}")
    for asset in ("server.js", ".next/BUILD_ID", "public/sw.js", ".next/static"):
        if not (player / asset).exists():
            raise FileNotFoundError(
                f"Missing Web component {asset}. Repair the installation."
            )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {"SYSTEMROOT", "TEMP", "TMP", "WINDIR", "LOCALAPPDATA", "USERPROFILE"}
    }
    env.update(
        HOSTNAME="127.0.0.1",
        PORT=str(port),
        NODE_ENV="production",
        NEXT_TELEMETRY_DISABLED="1",
        ZENSTREAM_SAME_ORIGIN="1",
    )
    child = subprocess.Popen(
        [str(root / "node.exe"), "--require", str(root / "parent.cjs"), "server.js"],
        cwd=player,
        env=env,
        stdin=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stop = threading.Event()
    try:
        deadline = time.monotonic() + 40
        while not server.should_exit:
            if child.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(
                    "Web startup failed. Restore the bundled player or repair the installation."
                )
            if _healthy(origin, version):
                break
            time.sleep(0.2)
        if server.should_exit:
            raise RuntimeError("Startup cancelled")

        def monitor():
            failures = 0
            while not stop.wait(2):
                if child.poll() is None and _healthy(origin, version):
                    failures = 0
                    continue
                failures += 1
                if child.poll() is not None or failures >= 3:
                    if not stop.is_set():
                        print(
                            "Server error: Web player exited or stopped responding",
                            flush=True,
                        )
                        server.should_exit = True
                    return

        threading.Thread(target=monitor, daemon=True).start()
        print(f"Web {version} ready (pid {child.pid})", flush=True)
        yield origin
    finally:
        stop.set()
        child.stdin.close()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
