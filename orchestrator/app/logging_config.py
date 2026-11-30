from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import BinaryIO

from app.paths import metadata_directory

if os.name == "posix":
    import fcntl

_configured = False
_lock = __import__("threading").Lock()
_secret_pattern = re.compile(
    r"(?i)(api[_-]?key|token|password|secret|authorization|access)=?[^\s,;&\"']+"
)
_log_filename = re.compile(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d+)?\.log")


def redact(value: object) -> str:
    return _secret_pattern.sub(r"\1=<redacted>", str(value))


class ContextAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        context = {key: value for key, value in self.extra.items() if value is not None}
        prefix = " ".join(f"{key}={redact(value)}" for key, value in context.items())
        return (f"[{prefix}] {redact(msg)}" if prefix else redact(msg)), kwargs


class RedactingFormatter(logging.Formatter):
    """Redact interpolated arguments and exception tracebacks as well as messages."""

    def format(self, record):
        return redact(super().format(record))


class TimestampedLogHandler(logging.Handler):
    def __init__(self, directory: Path, *, max_bytes: int, backup_count: int):
        super().__init__()
        self._directory = directory
        self._max_bytes = max_bytes
        self._backup_count = backup_count
        self._stream: BinaryIO | None = None
        self._bytes_written = 0

    def _open_log(self) -> BinaryIO:
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        existing_suffixes = (
            int(path.stem[len(timestamp) + 1 :])
            for path in self._directory.glob(f"{timestamp}_*.log")
            if _log_filename.fullmatch(path.name)
        )
        next_number = max(existing_suffixes, default=-1) + 1
        for number in count(next_number):
            suffix = f"_{number:03d}" if number else ""
            path = self._directory / f"{timestamp}{suffix}.log"
            try:
                stream = path.open("xb")
            except FileExistsError:
                continue
            if os.name == "posix":
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                except OSError:
                    stream.close()
                    raise
            return stream

    def _prune_logs(self) -> None:
        # Newest files are retained by creation name. An older log may still
        # belong to another process, so only remove files that can be retired.
        try:
            logs = sorted(
                (
                    path
                    for path in self._directory.iterdir()
                    if _log_filename.fullmatch(path.name)
                ),
                key=lambda path: (path.stem[:19], int(path.stem[20:] or 0)),
                reverse=True,
            )
        except OSError:
            return
        for path in logs[self._backup_count + 1 :]:
            if self._stream is not None and path == Path(self._stream.name):
                continue
            try:
                if path.is_symlink():
                    continue
                if os.name == "posix":
                    with path.open("rb") as stream:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        path.unlink()
                else:
                    # Windows prevents unlinking an active Python log stream.
                    path.unlink()
            except OSError:
                continue

    def emit(self, record: logging.LogRecord) -> None:
        if self._closed:
            return
        try:
            data = (self.format(record) + "\n").encode("utf-8", "backslashreplace")
            if self._stream is None or (
                self._bytes_written
                and self._bytes_written + len(data) > self._max_bytes
            ):
                stream = self._open_log()
                if self._stream is not None:
                    self._stream.close()
                self._stream = stream
                self._bytes_written = 0
                self._prune_logs()
            self._stream.write(data)
            self._bytes_written += len(data)
            self._stream.flush()
        except RecursionError:
            raise
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        with self.lock:
            try:
                if self._stream is not None:
                    self._stream.close()
            finally:
                self._stream = None
                super().close()


def log_directory():
    return metadata_directory() / "logs"


def configure_logging() -> None:
    global _configured
    if _configured:
        return
    with _lock:
        if _configured:
            return
        level = getattr(
            logging, os.getenv("ZENSTREAM_LOG_LEVEL", "INFO").upper(), logging.INFO
        )
        root = logging.getLogger("zenstream")
        root.setLevel(level)
        root.propagate = False
        formatter = RedactingFormatter(
            "%(asctime)s %(levelname)s [%(threadName)s] %(name)s %(message)s"
        )
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        console.setLevel(level)
        root.addHandler(console)
        directory = log_directory()
        directory.mkdir(parents=True, exist_ok=True)
        file_handler = TimestampedLogHandler(
            directory,
            max_bytes=10 * 1024 * 1024,
            backup_count=5,
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.DEBUG)
        root.addHandler(file_handler)
        lumi_logger = logging.getLogger("lumi")
        lumi_logger.setLevel(level)
        lumi_logger.propagate = False
        for handler in root.handlers:
            if handler not in lumi_logger.handlers:
                lumi_logger.addHandler(handler)
        for logger_name in ("uvicorn.access", "uvicorn.error"):
            external_logger = logging.getLogger(logger_name)
            for handler in external_logger.handlers:
                handler.setFormatter(formatter)
        _configured = True


def get_logger(name: str, **context) -> logging.LoggerAdapter:
    configure_logging()
    return ContextAdapter(logging.getLogger(f"zenstream.{name}"), context)
