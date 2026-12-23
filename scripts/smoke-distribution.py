"""Run from the repository root with the paired Web checkout and windows or docker."""

import json
import os
import secrets
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

web = Path(sys.argv[1]).resolve()
if sys.argv[2] not in ("windows", "docker"):
    raise ValueError("Expected windows or docker")
docker = sys.argv[2] == "docker"
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    port = str(sock.getsockname()[1])
with tempfile.TemporaryDirectory(prefix="zenstream-task2-") as tmp:
    root = Path(tmp)
    media = root / "Movies"
    meta = root / "Metadata"
    media.mkdir()
    meta.mkdir()
    sp.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:duration=36",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=36",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            media / "Spectrum (2026).mp4",
        ],
        check=True,
    )
    env = dict(
        {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("ZENSTREAM_", "ORCHESTRATOR_", "COMPOSE_", "CORS_"))
        },
        SECRET_KEY=secrets.token_hex(32),
        METADATA_PATH=str(meta),
        LIBRARY_PATH=str(media),
        ZENSTREAM_PORT="0",
        ORCHESTRATOR_PORT=port,
        ORCHESTRATOR_HOST="127.0.0.1",
        PYTHONUNBUFFERED="1",
    )
    if docker:
        (root / "empty.env").touch()
        cfg = root / "local.json"
        cfg.write_text(
            json.dumps(
                {
                    "services": {
                        k: {"image": f"zenstream-task2-{i}:1.13.0"}
                        for k, i in [("orchestrator", "api"), ("player", "player")]
                    }
                }
            )
        )
        cmd = [
            "docker",
            "compose",
            "--env-file",
            str(root / "empty.env"),
            "-p",
            "zst2" + secrets.token_hex(4),
            "-f",
            "compose.server.yaml",
            "-f",
            str(cfg),
        ]
    else:
        backend = Path("dist/backend").resolve()
        venv = root / "runtime"
        shutil.copytree(backend / "venv-template", venv)
        (venv / "pyvenv.cfg").write_text(
            "home = "
            + str(backend / "python-base")
            + "\ninclude-system-site-packages = false\nversion = "
            + (backend / "runtime-version.txt").read_text().strip()
            + "\n"
        )
        src = backend / "source"

        def launch():
            return sp.Popen(
                [
                    venv / "Scripts/python.exe",
                    src / "orchestrator/launcher_entry.py",
                    "--unified",
                    str(root / "players"),
                ],
                cwd=src,
                env=env,
                stdin=sp.PIPE,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
            )

        proc = launch()
    try:
        if docker:
            sp.run(
                cmd + ["up", "--wait", "--wait-timeout", "200", "--no-build"],
                env=env,
                check=True,
            )
            origin = (
                "http://"
                + sp.check_output(
                    cmd + ["port", "gateway", "8080"], env=env, text=True
                ).strip()
            )
        else:
            origin = "http://127.0.0.1:" + port
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError("Windows startup failed")
                try:
                    urllib.request.urlopen(origin + "/health/ready", timeout=2)
                    break
                except OSError:
                    time.sleep(0.6)
            else:
                raise RuntimeError("Readiness timeout")
        sp.run(
            [
                "node",
                "scripts/smoke-player.mjs",
                str(web),
                origin,
                str(meta),
                "/media" if docker else str(media),
            ],
            check=True,
        )
        if not docker:
            marker = (meta / ".zenstream-instance").read_text()
            second = launch()
            try:
                assert second.wait(12) != 0
            finally:
                if second.poll() is None:
                    second.communicate(b"shutdown\n", timeout=25)
            proc.communicate(b"shutdown\n", timeout=25)
            assert proc.returncode == 0
            proc = launch()
            for _ in range(100):
                try:
                    assert not json.load(
                        urllib.request.urlopen(origin + "/api/setup/status", timeout=2)
                    )["setupRequired"]
                    assert (meta / ".zenstream-instance").read_text() == marker
                    print("Port conflict and restart passed")
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                raise RuntimeError("restart failed")
    finally:
        if docker:
            sp.run(cmd + ["down"], env=env, check=True)
        elif proc.poll() is None:
            proc.communicate(b"shutdown\n", timeout=30)
