from __future__ import annotations

import logging
import multiprocessing
import os
import sys
import threading
import time
from collections.abc import Iterator

import uvicorn
from dotenv import load_dotenv

logger = logging.getLogger("zenstream.launcher")


def _launcher_commands() -> Iterator[str]:
    """Read launcher commands without an outstanding synchronous Windows pipe read.

    An idle stdin read can block native DLL initialization that inspects the same
    standard handle, including NumPy's OpenBLAS dependency.
    """
    if sys.platform != "win32":
        yield from sys.stdin
        return

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.PeekNamedPipe.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    handle = kernel32.GetStdHandle(-10)
    buffer = ctypes.create_string_buffer(4096)
    available = wintypes.DWORD()
    received = wintypes.DWORD()
    pending = b""
    while True:
        if not kernel32.PeekNamedPipe(
            handle, None, 0, None, ctypes.byref(available), None
        ):
            error = ctypes.get_last_error()
            if error == 109:
                break
            raise ctypes.WinError(error)
        if not available.value:
            time.sleep(0.05)
            continue
        if not kernel32.ReadFile(
            handle,
            buffer,
            min(len(buffer), available.value),
            ctypes.byref(received),
            None,
        ):
            error = ctypes.get_last_error()
            if error == 109:
                break
            raise ctypes.WinError(error)
        if not received.value:
            break
        pending += buffer.raw[: received.value]
        while b"\n" in pending:
            command, pending = pending.split(b"\n", 1)
            yield command.decode("utf-8", errors="replace")
    if pending:
        yield pending.decode("utf-8", errors="replace")


def _watch_launcher(server: uvicorn.Server) -> None:
    """Stop Uvicorn when the launcher requests shutdown or closes its pipe."""
    try:
        for command in _launcher_commands():
            if command.strip().lower() == "shutdown":
                logger.info("launcher shutdown requested source=control_pipe")
                return
        logger.info("launcher control pipe closed; stopping backend")
    except (OSError, ValueError):
        logger.warning("launcher control pipe failed; stopping backend", exc_info=True)
    finally:
        server.should_exit = True


def main() -> int:
    load_dotenv()
    config = uvicorn.Config(
        "app.app:app",
        host=os.getenv("ORCHESTRATOR_HOST", "127.0.0.1"),
        port=int(os.getenv("ORCHESTRATOR_PORT", "9088")),
        reload=False,
    )
    server = uvicorn.Server(config)
    watcher = threading.Thread(
        target=_watch_launcher,
        args=(server,),
        name="zenstream-launcher-control",
        daemon=True,
    )
    watcher.start()
    if "--unified" not in sys.argv:
        server.run()
        return 0 if server.started else 1

    from contextlib import ExitStack
    from pathlib import Path

    from app.windows_player import route_player, running_player

    root = Path(__file__).resolve().parents[2]
    # This profile belongs to the launcher, never to the writable media mounts.
    profile = Path(sys.argv[sys.argv.index("--unified") + 1])
    with ExitStack() as stack:
        try:
            import socket

            # Uvicorn's SO_REUSEADDR allows a second listener on Windows.
            family = socket.AF_INET6 if ":" in config.host else socket.AF_INET
            sock = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            if sys.platform == "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind((config.host, config.port))
            except OSError as exc:
                print(
                    f"Server error: attempting to bind {config.host}:{config.port}: {exc}",
                    flush=True,
                )
                return 1
            origin = None
            pointer = profile / "active-player"
            if pointer.is_file():
                import re

                digest = pointer.read_text(encoding="ascii").strip()
                if re.fullmatch("[a-f0-9]{64}", digest):
                    try:
                        origin = stack.enter_context(
                            running_player(root, server, profile / digest)
                        )
                    except (OSError, ValueError, RuntimeError, KeyError) as exc:
                        print(
                            f"Web update rejected, using bundled player: {exc}",
                            flush=True,
                        )
            if origin is None:
                origin = stack.enter_context(
                    running_player(root, server, root / "player")
                )
            from app.app import app

            config.app = route_player(app, origin)
            config.interface = "asgi3"
            # A disconnected stream can leave a pending ASGI task. Allow the
            # lifespan hooks to flush sessions before the launcher deadline.
            config.timeout_graceful_shutdown = 5
            server.run(sockets=[sock])
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            print(f"Server error: {exc}", flush=True)
            return 1
    return 0 if server.started else 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
