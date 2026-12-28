"""Durable reservation for asynchronous subtitle writes to a directory."""

import json
import os
import time
import uuid
from pathlib import Path

from fastapi import HTTPException

PRE_SUBMISSION_RECOVERY_SECONDS = 120
UNCERTAIN_OUTCOME_RECOVERY_SECONDS = 15 * 60


def subtitle_destination(target):
    """Use a canonical media directory so path aliases share a reservation."""
    try:
        root = Path(target.library_directory).resolve(strict=True)
        relative = Path(target.relative_path)
        if relative.is_absolute() or ".." in relative.parts or not root.is_dir():
            raise HTTPException(409, "The subtitle destination is unavailable.")
        path = root
        for part in relative.parts:
            path = path / part
            if path.is_symlink():
                raise HTTPException(409, "The subtitle destination is unavailable.")
        media = path.resolve(strict=True)
    except (OSError, ValueError, RuntimeError) as error:
        raise HTTPException(409, "The subtitle destination is unavailable.") from error
    if not media.is_relative_to(root) or not media.is_file():
        raise HTTPException(409, "The subtitle destination is unavailable.")
    return os.path.normcase(str(media.parent))


class SubtitlePendingWrites:
    def __init__(self, db):
        self.db = db

    def reserve(self, destination, kind):
        operation_id = uuid.uuid4().hex
        with self.db.transaction() as cursor:
            self._recover_expired(cursor, int(time.time()))
            cursor.execute(
                "INSERT OR IGNORE INTO subtitle_pending_writes "
                "(destination, operation_id, kind, state, created_at) "
                "VALUES (?, ?, ?, 'reserved', ?)",
                (destination, operation_id, kind, int(time.time())),
            )
            if cursor.rowcount != 1:
                raise HTTPException(409, "A subtitle write is already processing.")
        return operation_id

    def submitted(self, operation_id, metadata=None):
        values = dict(metadata or {})
        values["submittedAt"] = int(time.time())
        with self.db.transaction() as cursor:
            cursor.execute(
                "UPDATE subtitle_pending_writes SET state='submitted', metadata=? "
                "WHERE operation_id=? AND state='reserved'",
                (json.dumps(values, separators=(",", ":")), operation_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Subtitle reservation was lost")

    def _recover_expired(self, cursor, now):
        rows = cursor.execute(
            "SELECT operation_id,state,created_at,metadata FROM subtitle_pending_writes"
        ).fetchall()
        recovered = []
        for operation_id, state, created_at, raw_metadata in rows:
            try:
                metadata = json.loads(raw_metadata)
            except (TypeError, ValueError):
                metadata = {}
            if state == "reserved":
                if now - created_at >= PRE_SUBMISSION_RECOVERY_SECONDS:
                    cursor.execute(
                        "DELETE FROM subtitle_pending_writes "
                        "WHERE operation_id=? AND state='reserved'",
                        (operation_id,),
                    )
                continue
            # A sync can run longer than the generic recovery window. Only
            # the source-bound status check can verify that its jobs stopped.
            if metadata.get("syncEnabled") is True:
                continue
            submitted_at = metadata.get("submittedAt", created_at)
            if (
                state != "submitted"
                or isinstance(submitted_at, bool)
                or not isinstance(submitted_at, int)
                or now - submitted_at < UNCERTAIN_OUTCOME_RECOVERY_SECONDS
            ):
                continue
            entity_id = metadata.get("entityId")
            source_id = metadata.get("sourceId")
            if not isinstance(entity_id, str) or not isinstance(source_id, str):
                continue
            cursor.execute(
                "INSERT OR IGNORE INTO subtitle_write_history "
                "(operation_id,entity_id,source_id,outcome,finished_at) "
                "VALUES (?,?,?,'unconfirmed',?)",
                (operation_id, entity_id, source_id, now),
            )
            cursor.execute(
                "DELETE FROM subtitle_pending_writes "
                "WHERE operation_id=? AND state='submitted'",
                (operation_id,),
            )
            recovered.append((entity_id, source_id))
        return recovered

    def recover_expired(self, now=None):
        """Release only expired local leases, preserving uncertain outcomes."""
        with self.db.transaction() as cursor:
            return self._recover_expired(
                cursor, int(time.time()) if now is None else int(now)
            )

    def release_before_submission(self, operation_id):
        self.db.write(
            "DELETE FROM subtitle_pending_writes "
            "WHERE operation_id=? AND state='reserved'",
            (operation_id,),
        )

    def get(self, destination):
        rows = self.db.read_execute(
            "SELECT operation_id,kind,state,metadata FROM subtitle_pending_writes "
            "WHERE destination=?",
            (destination,),
        )
        if not rows:
            return None
        operation_id, kind, state, metadata = rows[0]
        return {
            "id": operation_id,
            "kind": kind,
            "state": state,
            "metadata": json.loads(metadata),
        }

    def release_terminal(self, operation_id, outcome):
        if outcome not in {"unconfirmed", "failed"}:
            raise ValueError("Invalid subtitle outcome")
        with self.db.transaction() as cursor:
            cursor.execute(
                "SELECT metadata FROM subtitle_pending_writes WHERE operation_id=? AND state='submitted'",
                (operation_id,),
            )
            row = cursor.fetchone()
            if not row:
                return
            metadata = json.loads(row[0])
            cursor.execute(
                "INSERT INTO subtitle_write_history (operation_id,entity_id,source_id,outcome,finished_at) VALUES (?,?,?,?,?)",
                (
                    operation_id,
                    metadata["entityId"],
                    metadata["sourceId"],
                    outcome,
                    int(time.time()),
                ),
            )
            cursor.execute(
                "DELETE FROM subtitle_pending_writes WHERE operation_id=? AND state='submitted'",
                (operation_id,),
            )

    def latest_outcome(self, entity_id, source_id):
        rows = self.db.read_execute(
            "SELECT outcome FROM subtitle_write_history WHERE entity_id=? AND source_id=? ORDER BY finished_at DESC, rowid DESC LIMIT 1",
            (entity_id, source_id),
        )
        return rows[0][0] if rows else None
