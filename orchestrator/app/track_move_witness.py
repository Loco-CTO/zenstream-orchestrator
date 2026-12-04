"""Bounded, exact content evidence for state-bearing audio moves."""

from __future__ import annotations

import hashlib
import os
import stat
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from app.logging_config import get_logger

MAX_TRACK_BYTES = 16 * 1024 * 1024
MAX_RECONCILE_BYTES = 64 * 1024 * 1024
MAX_RECONCILE_FILES = 16
MAX_PENDING = 32
CHUNK_SIZE = 1024 * 1024
HASH_PREFIX = "audio-move-sha256-v1:"
STALE_HASH = HASH_PREFIX + "stale"
logger = get_logger("track-move-witness")

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="track-move-witness")
_pending: set[tuple[int, str]] = set()
_lock = threading.Lock()


@dataclass(frozen=True)
class TrackFile:
    entity_id: str
    file_id: str
    relative_path: str
    size: int
    modified_ns: int
    witness: str | None

    @property
    def has_witness_marker(self):
        return bool(self.witness and self.witness.startswith(HASH_PREFIX))

    @property
    def witness_digest(self) -> str | None:
        if not self.has_witness_marker:
            return None
        digest = self.witness.removeprefix(HASH_PREFIX).partition(":")[0]
        if (
            len(digest) == 64
            and all(char in "0123456789abcdef" for char in digest)
            and self.witness == self.bind_digest(digest)
        ):
            return digest
        return None

    def bind_digest(self, digest):
        return f"{HASH_PREFIX}{digest}:{self.size}:{self.modified_ns}"

    def path(self, root: Path) -> Path | None:
        path = root / self.relative_path
        try:
            # Do not follow a replaced or escaped library path.
            path.relative_to(root)
            if path.resolve(strict=True) == path:
                return path
        except (OSError, RuntimeError, ValueError):
            pass
        return None


def _change_token(handle, info):
    if os.name != "nt":
        return info.st_ctime_ns

    # Python's Windows st_ctime is the creation time, not the change time.
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation", ctypes.c_int64),
            ("access", ctypes.c_int64),
            ("write", ctypes.c_int64),
            ("change", ctypes.c_int64),
            ("attributes", wintypes.DWORD),
        ]

    getter = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    getter.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    getter.restype = wintypes.BOOL
    basic = FileBasicInfo()
    if not getter(
        msvcrt.get_osfhandle(handle.fileno()),
        0,
        ctypes.byref(basic),
        ctypes.sizeof(basic),
    ):
        return None
    return basic.change or None


def _open(path):
    flags = (
        getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    return (
        path.open("rb", buffering=0)
        if not flags
        else os.fdopen(os.open(path, os.O_RDONLY | flags), "rb", buffering=0)
    )


def _token(handle, observation):
    info = os.fstat(handle.fileno())
    if (
        not stat.S_ISREG(info.st_mode)
        or not info.st_ino
        or info.st_size != observation.size
        or info.st_mtime_ns != observation.modified_ns
    ):
        return None
    changed = _change_token(handle, info)
    if changed is None:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def current_token(root, observation):
    path = observation.path(root)
    if path is None:
        return None
    try:
        with _open(path) as handle:
            return _token(handle, observation)
    except OSError:
        return None


def read_witness(root, observation, should_stop=lambda: False):
    """Return the exact SHA-256 only for a bounded, stable file snapshot."""
    if not 0 < observation.size <= MAX_TRACK_BYTES or should_stop():
        return None
    path = observation.path(root)
    if path is None:
        return None
    digest = hashlib.sha256()
    try:
        with _open(path) as handle:
            token = _token(handle, observation)
            if token is None:
                return None
            remaining = observation.size
            while remaining:
                if should_stop():
                    return None
                block = handle.read(min(CHUNK_SIZE, remaining))
                if not block:
                    return None
                digest.update(block)
                remaining -= len(block)
            if should_stop() or handle.read(1) or _token(handle, observation) != token:
                return None
        if current_token(root, observation) != token:
            return None
    except OSError:
        return None
    return digest.hexdigest(), token


_TRACK_QUERY = (
    "SELECT f.entity_id,f.id,f.relative_path,f.size,f.modified_ns,f.file_hash"
    " FROM media_files f JOIN library_entities e ON e.id=f.entity_id"
    " WHERE e.entity_type='track' AND f.role='media'"
)


def track_files(db, entity_ids):
    result: dict[str, list[TrackFile]] = defaultdict(list)
    for i in range(0, len(entity_ids), 300):
        batch = entity_ids[i : i + 300]
        markers = ",".join("?" for _ in batch)
        for row in db.execute(_TRACK_QUERY + f" AND f.entity_id IN ({markers})", batch):
            item = TrackFile(*row)
            result[item.entity_id].append(item)
    return result


_CAPTURE_QUERY = (
    _TRACK_QUERY + " AND f.entity_id=? AND EXISTS (SELECT 1 FROM user_item_state s"
    " WHERE s.entity_id=f.entity_id AND (s.favorite=1 OR s.position_seconds>0"
    " OR s.played=1 OR s.play_count>0))"
)


def _capture(db, entity_id):
    if "file_hash" not in {
        row[1] for row in db.execute("PRAGMA table_info(media_files)")
    }:
        return
    rows = db.execute(_CAPTURE_QUERY, (entity_id,))
    if len(rows) != 1:
        return
    item = TrackFile(*rows[0])
    if item.witness_digest is not None:
        return
    result = db.execute(
        "SELECT l.directory FROM library_entities e JOIN libraries l ON l.id=e.library_id WHERE e.id=?",
        (entity_id,),
    )
    if not result or not result[0][0]:
        return
    directory = result[0][0]
    root = Path(directory).resolve()
    evidence = read_witness(root, item)
    if evidence is None:
        return
    digest, token = evidence
    # Read the live path before writer admission, so a slow filesystem
    # cannot block unrelated SQLite writers. Recheck the persisted binding
    # inside the transaction after acquiring writer admission.
    if current_token(root, item) != token:
        return
    with db.transaction() as cursor:
        row = cursor.execute(_CAPTURE_QUERY, (entity_id,)).fetchall()
        live_directory = cursor.execute(
            "SELECT l.directory FROM library_entities e JOIN libraries l ON l.id=e.library_id WHERE e.id=?",
            (entity_id,),
        ).fetchone()
        if row != [rows[0]] or live_directory != (directory,):
            return
        cursor.execute(
            "UPDATE media_files SET file_hash=? WHERE id=?",
            (item.bind_digest(digest), item.file_id),
        )


def enqueue_track_witness(db, entity_id):
    """Best effort; never wait for a queue slot or do I/O on the state request."""
    db_path = getattr(db, "db_file", None)
    if not isinstance(db_path, (str, Path)) or not db_path or db_path == ":memory:":
        return
    key = (id(getattr(db, "_database", db)), entity_id)
    with _lock:
        if key in _pending or len(_pending) >= MAX_PENDING:
            return
        _pending.add(key)
    try:
        future = _executor.submit(_capture, db, entity_id)
    except RuntimeError:
        with _lock:
            _pending.discard(key)
        return

    def done(future):
        with _lock:
            _pending.discard(key)
        if not future.cancelled() and future.exception() is not None:
            logger.debug(
                "could not record track move evidence", exc_info=future.exception()
            )

    future.add_done_callback(done)


@dataclass(frozen=True)
class TrackMove:
    old: TrackFile
    new: TrackFile
    candidates: tuple[tuple[TrackFile, tuple], ...]

    def files_still_apply(self, root):
        # A deleted/reappearing old path is not a definite move. Also
        # reject a stale scan of any candidate when checking uniqueness.
        try:
            (root / self.old.relative_path).lstat()
        except FileNotFoundError:
            return all(
                current_token(root, item) == token for item, token in self.candidates
            )
        except OSError:
            pass
        return False

    def binding_still_applies(self, cursor):
        rows = cursor.execute(
            _TRACK_QUERY + " AND f.entity_id IN (?,?)",
            (self.old.entity_id, self.new.entity_id),
        )
        current = {TrackFile(*row) for row in rows}
        return current == {self.old, self.new}

    def adopt_binding(self, cursor):
        cursor.execute(
            "UPDATE media_files SET file_hash=? WHERE id=?",
            (self.new.bind_digest(self.old.witness_digest), self.old.file_id),
        )


def find_track_moves(db, root, old_ids, new_ids, should_stop):
    """Return verified moves and IDs excluded from the legacy stat matcher."""
    old = track_files(db, old_ids)
    witnessed = {
        entity_id
        for entity_id, files in old.items()
        if any(f.has_witness_marker for f in files)
    }
    if not witnessed:
        return [], set()
    new = track_files(db, new_ids)
    old_by_size = defaultdict(list)
    new_by_size = defaultdict(list)
    for files in old.values():
        for item in files:
            old_by_size[item.size].append(item)
    for files in new.values():
        for item in files:
            new_by_size[item.size].append(item)

    excluded = set(witnessed)
    moves = []
    remaining_bytes = MAX_RECONCILE_BYTES
    remaining_files = MAX_RECONCILE_FILES
    for size in sorted({f.size for e in witnessed for f in old[e]}):
        originals, candidates = old_by_size[size], new_by_size[size]
        excluded.update(f.entity_id for f in candidates)
        # A partially known or partially read bucket is not unique evidence.
        if (
            not candidates
            or not 0 < size <= MAX_TRACK_BYTES
            or len(candidates) > remaining_files
            or len(candidates) * size > remaining_bytes
            or any(
                len(old[f.entity_id]) != 1 or f.witness_digest is None
                for f in originals
            )
            or any(len(new[f.entity_id]) != 1 for f in candidates)
        ):
            continue
        remaining_bytes -= len(candidates) * size
        remaining_files -= len(candidates)
        live_by_hash = defaultdict(list)
        old_by_hash = defaultdict(list)
        for original in originals:
            old_by_hash[original.witness_digest].append(original)
        for candidate in candidates:
            evidence = read_witness(root, candidate, should_stop)
            if evidence is None:
                break
            digest, token = evidence
            live_by_hash[digest].append((candidate, token))
        else:
            observed = tuple(pair for group in live_by_hash.values() for pair in group)
            for digest, sources in old_by_hash.items():
                targets = live_by_hash.get(digest, ())
                if len(sources) == len(targets) == 1:
                    candidate, _ = targets[0]
                    moves.append(TrackMove(sources[0], candidate, observed))
    return moves, excluded
