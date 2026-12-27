"""Validate and back up an existing installation before opening its writer."""

import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from cryptography.fernet import InvalidToken


@contextmanager
def startup_lock(directory):
    # A separate SQLite lock serializes processes without blocking Alembic's writer.
    with closing(sqlite3.connect(directory / ".startup-lock", timeout=60)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        yield


def _identity(connection):
    row = connection.execute(
        "SELECT instance_id FROM offline_server WHERE id=1"
    ).fetchone()
    if not row or not row[0]:
        raise RuntimeError(
            "Missing offline server identity. Restore the original database."
        )
    return row[0]


def _check_secrets(connection):
    from app.models.metadata import _fernet

    for (ciphertext,) in connection.execute(
        "SELECT ciphertext FROM metadata_credentials"
    ):
        try:
            _fernet().decrypt(ciphertext.encode("ascii"))
        except (InvalidToken, ValueError, AttributeError):
            raise RuntimeError(
                "Cannot read metadata credentials. Restore the original SECRET_KEY and database."
            ) from None


def _backup(connection, path):
    directory = path.parent / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / f"before-server-settings-{uuid4().hex}.db"
    pending = target.with_suffix(".partial")
    pending.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(pending)) as backup:
        connection.backup(backup)
        if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError(
                "Database backup failed integrity check. Upgrade stopped."
            )

    pending.replace(target)


def preflight(path: Path, generation, scripts):
    marker = path.parent / ".zenstream-instance"
    expected = os.getenv("ZENSTREAM_EXPECTED_INSTANCE_ID")
    if marker.exists():
        recorded = marker.read_text(encoding="utf-8").strip()
        if not recorded or (expected and expected != recorded):
            raise RuntimeError("Installation identity mismatch. Check METADATA_PATH.")
        expected = recorded
    if not path.exists():
        if (
            expected
            or path.is_symlink()
            or any(path.parent.glob("orchestrator.db*"))
            or (path.parent / "backups").exists()
        ):
            raise RuntimeError(
                "Missing server database. Check METADATA_PATH and restore the original installation."
            )
        return None
    if not path.stat().st_size:
        raise RuntimeError("Empty server database. Restore the original installation.")
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    ) as source:
        tables = {
            name
            for (name,) in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"schema_metadata", "alembic_version"} <= tables:
            raise RuntimeError(
                "Unrecognized server database. Restore a supported backup."
            )
        schema = source.execute(
            "SELECT value FROM schema_metadata WHERE key='generation'"
        ).fetchone()
        revisions = source.execute("SELECT version_num FROM alembic_version").fetchall()
        if len(revisions) != 1:
            raise RuntimeError("Unrecognized server schema. Upgrade stopped.")
        revision = revisions[0][0]
        if revision not in {item.revision for item in scripts.walk_revisions()}:
            raise RuntimeError("Unknown database revision. Upgrade stopped.")
        expected_generation = (
            "catalog-projection-v1" if revision < "0005_" else generation
        )
        if schema != (expected_generation,):
            raise RuntimeError("Unrecognized server schema. Upgrade stopped.")
        identity = _identity(source) if "offline_server" in tables else None
        if (expected and identity != expected) or (
            revision >= "0064_" and not identity
        ):
            raise RuntimeError("Installation identity mismatch. Check METADATA_PATH.")
        unclaimed = (
            "server_setup" in tables
            and source.execute(
                "SELECT 1 FROM server_setup WHERE id=1 AND state='unclaimed'"
            ).fetchone()
        )
        if not unclaimed:
            if revision >= "0080_":
                administrator = source.execute(
                    "SELECT 1 FROM users WHERE role='root' AND disabled=0 LIMIT 1"
                ).fetchone()
            else:
                administrator = (
                    "admins" in tables
                    and source.execute("SELECT 1 FROM admins LIMIT 1").fetchone()
                )
            if not administrator:
                raise RuntimeError(
                    "Existing installation has no administrator. Restore administrator data."
                )
        _check_secrets(source)
        if revision != scripts.get_current_head():
            _backup(source, path)
        return identity


def confirm_identity(db, previous):
    rows = db.execute("SELECT instance_id FROM offline_server WHERE id=1")
    if not rows or not rows[0][0] or (previous and previous != rows[0][0]):
        raise RuntimeError(
            "Server identity changed during migration. Restore the backup."
        )
    identity = rows[0][0]
    marker = Path(db.db_file).parent / ".zenstream-instance"
    if not marker.exists():
        temporary = marker.with_suffix(f".{uuid4().hex}.tmp")
        temporary.write_text(identity, encoding="utf-8")
        temporary.replace(marker)
    return identity
