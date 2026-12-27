"""Single-use installation claim and resumable server setup."""

import contextlib
import hashlib
import hmac
import os
import secrets
import time
import uuid
from pathlib import Path
from typing import Literal

from app.passwords import password_hasher
from pydantic import BaseModel, ConfigDict, Field, SecretStr

CODE_LIFETIME = 15 * 60


class Claim(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    code: SecretStr = Field(min_length=1, max_length=128)
    username: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    password: SecretStr = Field(min_length=12, max_length=128)


class Progress(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    step: Literal["library", "review"]


class SetupConflict(Exception):
    pass


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _file(db):
    return Path(db.db_file).parent / ".zenstream-setup-code"


def initialize(db):
    """Runs under the installation startup lock. Keep a valid code on restart."""
    path = _file(db)
    with db.transaction() as cursor:
        row = cursor.execute(
            "SELECT state,code_hash,expires_at FROM server_setup WHERE id=1"
        ).fetchone()
        has_admin = cursor.execute(
            "SELECT 1 FROM users WHERE role='root' AND disabled=0 LIMIT 1"
        ).fetchone()
        if not row or bool(has_admin) != (row[0] != "unclaimed"):
            raise RuntimeError(
                "Inconsistent setup state. Restore the original installation."
            )
        state, digest, expires = row
        if state != "unclaimed":
            return
        if (
            digest
            and expires
            and expires > time.time()
            and path.is_file()
            and not path.is_symlink()
            and hmac.compare_digest(
                _digest(path.read_text(encoding="ascii").strip()), digest
            )
        ):
            return
        code = secrets.token_urlsafe(32)
        tmp = path.with_suffix("." + secrets.token_hex(8))
        with os.fdopen(
            os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
            "w",
            encoding="ascii",
        ) as handle:
            handle.write(code)
        tmp.replace(path)
        cursor.execute(
            "UPDATE server_setup SET code_hash=?,expires_at=? WHERE id=1",
            (_digest(code), int(time.time()) + CODE_LIFETIME),
        )
    print(
        "Open /web/setup/ and use .zenstream-setup-code in the metadata directory. The code expires in 15 minutes.",
        flush=True,
    )


def status(db):
    state = db.execute("SELECT state FROM server_setup WHERE id=1")[0][0]
    return {
        "state": state,
        "setupRequired": state != "ready",
        "claimRequired": state == "unclaimed",
    }


def claim(db, data):
    password = data.password.get_secret_value()
    if (
        not password.isascii()
        or not password.isprintable()
        or password.strip() != password
    ):
        raise ValueError(
            "Use printable ASCII characters without leading or trailing spaces."
        )
    digest = _digest(data.code.get_secret_value().strip())
    state, expected, expires = db.execute(
        "SELECT state,code_hash,expires_at FROM server_setup WHERE id=1"
    )[0]
    if state != "unclaimed":
        raise SetupConflict("The server has already been claimed. Sign in instead.")
    if (
        not expected
        or not expires
        or expires <= time.time()
        or not hmac.compare_digest(digest, expected)
    ):
        raise PermissionError("Invalid or expired setup code.")
    hashed = password_hasher.hash(password)
    with db.transaction() as cursor:
        cursor.execute(
            """UPDATE server_setup SET state='configuring',step='library',code_hash=NULL,expires_at=NULL
            WHERE id=1 AND state='unclaimed' AND code_hash=? AND expires_at>?
            AND NOT EXISTS(SELECT 1 FROM users WHERE role IN ('admin','root'))""",
            (digest, time.time()),
        )
        if cursor.rowcount != 1:
            raise SetupConflict("Setup changed. Reload and try again.")
        cursor.execute(
            "INSERT INTO users(id,username,password,role,disabled,password_scheme) "
            "VALUES(?,?,?,'root',0,'argon2id')",
            (str(uuid.uuid4()), data.username, hashed),
        )
        # Only a brand-new installation reaches this claim. Upgraded servers
        # retain their established lookup policy and all explicit choices.
        cursor.executemany(
            "INSERT OR IGNORE INTO metadata_settings(key,value,updated_at) VALUES(?, 'false', CURRENT_TIMESTAMP)",
            [
                (f"provider.enabled.{key}",)
                for key in ("musicbrainz", "coverartarchive")
            ],
        )
    # The transaction has already invalidated this code.
    with contextlib.suppress(OSError):
        _file(db).unlink(missing_ok=True)
    return data.username


def progress(db, step=None, username=None):
    with db.transaction() as cursor:
        state, saved = cursor.execute(
            "SELECT state,step FROM server_setup WHERE id=1"
        ).fetchone()
        library = cursor.execute(
            "SELECT id,name FROM libraries WHERE directory IS NOT NULL AND trim(directory)<>'' ORDER BY created_at,id LIMIT 1"
        ).fetchone()
        if state == "unclaimed":
            raise SetupConflict("Claim the server first.")
        if step is not None and state == "configuring":
            if step in ("review", "complete") and not library:
                raise SetupConflict("Add a physical media library first.")
            if step == "complete":
                owner = cursor.execute(
                    "SELECT id FROM users WHERE username=? AND role='root' AND disabled=0",
                    (username,),
                ).fetchone()
                if not owner:
                    raise SetupConflict(
                        "Sign in as the root administrator to complete setup."
                    )
                cursor.execute(
                    "INSERT OR IGNORE INTO user_library_access(user_id,library_id,created_at) "
                    "VALUES(?,?,CURRENT_TIMESTAMP)",
                    (owner[0], library[0]),
                )
                cursor.execute(
                    "UPDATE server_setup SET state='ready',step='complete',completed_at=CURRENT_TIMESTAMP WHERE id=1"
                )
                state = "ready"
            else:
                cursor.execute("UPDATE server_setup SET step=? WHERE id=1", (step,))
            saved = step
        elif state == "ready" and step not in (None, "complete"):
            raise SetupConflict("Setup is already complete.")
        return {
            "state": state,
            "step": saved,
            "library": library[1] if library else None,
        }
