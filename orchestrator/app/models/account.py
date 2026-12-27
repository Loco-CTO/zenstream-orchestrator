from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import ClassVar

from app.account_consolidation_scope import server_scope_digest
from app.config import Config
from app.models.metadata import _fernet
from app.passwords import password_hash_is_supported, password_hasher, verify_password
from cryptography.fernet import InvalidToken


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _encode_refresh_response(value: dict) -> str:
    encoded = json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _fernet().encrypt(encoded).decode("ascii")


def _decode_refresh_response(value: str) -> dict:
    try:
        decoded = _fernet().decrypt(value.encode("ascii")).decode("utf-8")
        response = json.loads(decoded)
    except (InvalidToken, UnicodeDecodeError, ValueError, TypeError) as error:
        raise RuntimeError("Stored refresh response cannot be decrypted") from error
    if not isinstance(response, dict):
        raise RuntimeError("Stored refresh response is malformed")
    return response


class RefreshTokenError(ValueError):
    pass


class Account:
    SESSION_DAYS = 90
    LEGACY_SESSION_DAYS = 7
    ACCESS_TOKEN_MINUTES = 15
    REFRESH_TOKEN_DAYS = 30
    MAX_PENDING_SESSION_TOUCHES = 10_000
    _pending_session_touches: ClassVar[dict[str, str]] = {}
    _session_touch_deadlines: ClassVar[dict[str, float]] = {}
    _session_touch_lock = threading.Lock()

    def __init__(self, db=None):
        self.db = db if db is not None else Config().database

    def role_for_user(self, user_id: str) -> str | None:
        rows = self.db.read_execute(
            "SELECT role FROM users WHERE id=? AND disabled=0", (user_id,)
        )
        return rows[0][0] if rows else None

    def _management_proof(
        self, actor_id: str | None, password: str | None
    ) -> tuple[str, str] | None:
        if actor_id is None or password is None:
            return None
        row = self._row(user_id=actor_id, read_only=True)
        if not row or row[4] or not verify_password(row[2], row[3], password):
            raise PermissionError("Current password is incorrect.")
        return row[2], row[3]

    @staticmethod
    def _authorize_management(
        cursor, actor_id: str | None, user_id: str, proof: tuple[str, str] | None
    ) -> str | None:
        if actor_id is None:
            return None
        actor = cursor.execute(
            "SELECT role,password,password_scheme FROM users WHERE id=? AND disabled=0",
            (actor_id,),
        ).fetchone()
        if not actor or actor[0] not in {"admin", "root"}:
            raise PermissionError("Administrator access is required.")
        target = cursor.execute(
            "SELECT role FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if not target:
            raise KeyError("User not found.")
        if target[0] != "member" and (actor[0] != "root" or proof is None):
            raise PermissionError(
                "Root administrator access and reauthentication are required."
            )
        if proof is not None and (actor[1], actor[2]) != proof:
            raise PermissionError("Current password is incorrect.")
        return actor[0]

    def _session_columns(self) -> set[str]:
        try:
            return {
                row[1]
                for row in self.db.read_execute("PRAGMA table_info(user_sessions)")
            }
        except Exception:
            return set()

    def _has_table(self, table_name: str) -> bool:
        try:
            return bool(
                self.db.read_execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                )
            )
        except Exception:
            return False

    def _supports_refresh_schema(self) -> bool:
        columns = self._session_columns()
        if not {
            "access_expires_at",
            "refresh_family_id",
            "revoked_at",
        }.issubset(columns):
            return False
        return self._has_table("user_refresh_tokens")

    def _row(
        self,
        *,
        user_id: str | None = None,
        username: str | None = None,
        read_only: bool = False,
    ):
        execute = self.db.read_execute if read_only else self.db.execute
        if user_id:
            rows = execute(
                "SELECT id,username,password,password_scheme,COALESCE(disabled,0) FROM users WHERE id=?",
                (user_id,),
            )
        else:
            rows = execute(
                "SELECT id,username,password,password_scheme,COALESCE(disabled,0) FROM users WHERE username=?",
                ((username or "").strip(),),
            )
        return rows[0] if rows else None

    @staticmethod
    def _public(row) -> dict:
        return {"id": row[0], "username": row[1], "disabled": bool(row[4])}

    def public(self, row) -> dict:
        value = self._public(row)
        from app.avatar import UserAvatarStore

        value["avatarVersion"] = UserAvatarStore(self.db).version(row[0])
        return value

    @staticmethod
    def _subtitle_permission_values(permissions: dict | None) -> tuple[bool, bool]:
        if permissions is None:
            return False, False
        if not isinstance(permissions, dict):
            raise TypeError("Subtitle permissions must be an object.")
        upload = permissions.get("allowSubtitleUploads", False)
        replacement = permissions.get("allowSubtitleReplacement", False)
        if type(upload) is not bool or type(replacement) is not bool:
            raise ValueError("Subtitle permissions must be true or false.")
        if replacement and not upload:
            raise ValueError("Subtitle replacement requires subtitle uploads.")
        return upload, replacement

    def subtitle_permissions(self, user_id: str) -> dict:
        rows = (
            self.db.read_execute(
                "SELECT allow_upload,allow_replacement FROM user_subtitle_permissions WHERE user_id=?",
                (user_id,),
            )
            if self._has_table("user_subtitle_permissions")
            else []
        )
        upload, replacement = rows[0] if rows else (0, 0)
        return {
            "allowSubtitleUploads": bool(upload),
            "allowSubtitleReplacement": bool(upload and replacement),
        }

    def set_subtitle_permissions(
        self,
        user_id: str,
        permissions: dict,
        *,
        actor_id: str,
        current_password: str | None = None,
    ) -> dict:
        if not isinstance(permissions, dict) or set(permissions) != {
            "allowSubtitleUploads",
            "allowSubtitleReplacement",
        }:
            raise ValueError("Both subtitle permissions are required.")
        upload, replacement = self._subtitle_permission_values(permissions)
        proof = self._management_proof(actor_id, current_password)
        with self.db.transaction() as cursor:
            self._authorize_management(cursor, actor_id, user_id, proof)
            cursor.execute(
                "INSERT INTO user_subtitle_permissions(user_id,allow_upload,allow_replacement) VALUES(?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET allow_upload=excluded.allow_upload,allow_replacement=excluded.allow_replacement",
                (user_id, int(upload), int(replacement)),
            )
        return self.subtitle_permissions(user_id)

    def create(
        self, username: str, password: str, *, subtitle_permissions: dict | None = None
    ) -> dict:
        username = username.strip()
        if not username or len(password) < 8 or not password.strip():
            raise ValueError(
                "A username and password of at least 8 characters are required."
            )
        upload, replacement = self._subtitle_permission_values(subtitle_permissions)
        supports_subtitle_permissions = self._has_table("user_subtitle_permissions")
        if (upload or replacement) and not supports_subtitle_permissions:
            raise ValueError(
                "Subtitle permissions are unavailable until the database is upgraded."
            )
        user_id = str(uuid.uuid4())
        try:
            with self.db.transaction() as cursor:
                cursor.execute(
                    "INSERT INTO users(id,username,password,password_scheme,disabled) VALUES(?,?,?,?,0)",
                    (user_id, username, password_hasher.hash(password), "argon2id"),
                )
                if supports_subtitle_permissions:
                    cursor.execute(
                        "INSERT INTO user_subtitle_permissions(user_id,allow_upload,allow_replacement) VALUES(?,?,?)",
                        (user_id, int(upload), int(replacement)),
                    )
        except sqlite3.IntegrityError as error:
            if str(error) == "UNIQUE constraint failed: users.username":
                raise ValueError("Username is already in use.") from error
            raise
        value = self.public(self._row(user_id=user_id, read_only=True))
        value["subtitlePermissions"] = self.subtitle_permissions(user_id)
        return value

    def _authenticate_password_row(self, username: str, password: str):
        row = self._row(username=username, read_only=True)
        if not row or row[4]:
            return None
        stored, scheme = row[2:4]
        if not verify_password(stored, scheme, password):
            return None
        if scheme != "argon2id" or password_hasher.check_needs_rehash(stored):
            replacement = password_hasher.hash(password)
            with self.db.transaction() as cursor:
                cursor.execute(
                    "UPDATE users SET password=?,password_scheme='argon2id' "
                    "WHERE id=? AND COALESCE(disabled,0)=0 AND password=? AND password_scheme=?",
                    (replacement, row[0], stored, scheme),
                )
                if cursor.rowcount != 1:
                    return None
            row = (*row[:2], replacement, "argon2id", row[4])
        return row

    def authenticate_password(self, username: str, password: str) -> dict | None:
        row = self._authenticate_password_row(username, password)
        return self.public(row) if row else None

    def login_session(
        self,
        username: str,
        password: str,
        *,
        device_metadata: dict | None = None,
        ip_address: str | None = None,
        supports_refresh: bool = False,
        require_administrator: bool = False,
    ) -> tuple[dict, dict] | None:
        verified = self._authenticate_password_row(username, password)
        if not verified:
            return None
        user_id, current_name, credential, scheme, _ = verified
        # Password verification runs outside the writer. Check the same
        # credential inside the transaction that records the new session.
        sql = (
            "SELECT 1 FROM users WHERE id=? AND username=? AND disabled=0 "
            "AND password=? AND password_scheme=?"
        )
        if require_administrator:
            sql += " AND role IN ('admin','root')"
        with self.db.transaction() as cursor:
            if not cursor.execute(
                sql, (user_id, current_name, credential, scheme)
            ).fetchone():
                return None
            session = self.create_session(
                user_id,
                device_metadata=device_metadata,
                ip_address=ip_address,
                supports_refresh=supports_refresh,
            )
        return self.public(verified), session

    def create_session(
        self,
        user_id: str,
        device_metadata: dict | None = None,
        ip_address: str | None = None,
        supports_refresh: bool = False,
    ) -> dict:
        token = secrets.token_urlsafe(48)
        session_id = str(uuid.uuid4())
        now = _now()
        refresh_schema = self._supports_refresh_schema()
        refresh_enabled = supports_refresh and refresh_schema
        expires = now + timedelta(
            days=self.SESSION_DAYS if refresh_enabled else self.LEGACY_SESSION_DAYS
        )
        access_expires = (
            now + timedelta(minutes=self.ACCESS_TOKEN_MINUTES)
            if refresh_enabled
            else expires
        )
        refresh_token = None
        refresh_expires = None
        family_id = None
        if refresh_enabled:
            refresh_token = secrets.token_urlsafe(48)
            refresh_expires = now + timedelta(days=self.REFRESH_TOKEN_DAYS)
            family_id = str(uuid.uuid4())
            with self.db.transaction() as cursor:
                cursor.execute(
                    "INSERT INTO user_sessions(id,user_id,token_hash,expires_at,created_at,last_seen_at,access_expires_at,refresh_family_id,revoked_at) VALUES(?,?,?,?,?,?,?,?,NULL)",
                    (
                        session_id,
                        user_id,
                        _token_hash(token),
                        _iso(expires),
                        _iso(now),
                        _iso(now),
                        _iso(access_expires),
                        family_id,
                    ),
                )
                cursor.execute(
                    "INSERT INTO user_refresh_tokens(id,session_id,user_id,family_id,token_hash,created_at,expires_at,used_at,revoked_at,replaced_by_id) VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)",
                    (
                        str(uuid.uuid4()),
                        session_id,
                        user_id,
                        family_id,
                        _token_hash(refresh_token),
                        _iso(now),
                        _iso(refresh_expires),
                    ),
                )
        elif refresh_schema:
            self.db.execute(
                "INSERT INTO user_sessions(id,user_id,token_hash,expires_at,created_at,last_seen_at,access_expires_at,refresh_family_id,revoked_at) VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                (
                    session_id,
                    user_id,
                    _token_hash(token),
                    _iso(expires),
                    _iso(now),
                    _iso(now),
                    _iso(access_expires),
                ),
            )
        else:
            self.db.execute(
                "INSERT INTO user_sessions(id,user_id,token_hash,expires_at,created_at,last_seen_at) VALUES(?,?,?,?,?,?)",
                (
                    session_id,
                    user_id,
                    _token_hash(token),
                    _iso(expires),
                    _iso(now),
                    _iso(now),
                ),
            )
        # Device rows are additive to the bearer-session contract.  The
        # lightweight account fixtures used by older tests may not have the
        # viewer tables yet, so the store safely reports unavailable there.
        from app.models.playback_viewer import PlaybackViewerStore

        PlaybackViewerStore(self.db).ensure_device(
            user_id,
            device_metadata,
            ip_address,
            session_id,
        )
        # Return the opaque session identifier alongside the bearer so
        # short-lived resource/socket tickets can be bound to this login.
        # Clients may ignore the field; it is never accepted as caller
        # identity on its own.
        result = {
            "token": token,
            "expiresAt": _iso(access_expires),
            "expiresIn": max(1, int((access_expires - now).total_seconds())),
            "sessionId": session_id,
        }
        if refresh_token and refresh_expires:
            result.update(
                {
                    "refreshToken": refresh_token,
                    "refreshExpiresAt": _iso(refresh_expires),
                    "refreshExpiresIn": max(
                        1, int((refresh_expires - now).total_seconds())
                    ),
                    "sessionExpiresAt": _iso(expires),
                }
            )
        return result

    def authenticate_token(self, token: str | None) -> dict | None:
        if not token:
            return None
        now = _iso()
        if self._supports_refresh_schema():
            rows = self.db.read_execute(
                "SELECT u.id,u.username,u.password,u.password_scheme,COALESCE(u.disabled,0),s.id "
                "FROM user_sessions s JOIN users u ON u.id=s.user_id "
                "WHERE s.token_hash=? AND s.access_expires_at>? AND s.expires_at>? "
                "AND s.revoked_at IS NULL AND COALESCE(u.disabled,0)=0",
                (_token_hash(token), now, now),
            )
        else:
            rows = self.db.read_execute(
                "SELECT u.id,u.username,u.password,u.password_scheme,COALESCE(u.disabled,0),s.id "
                "FROM user_sessions s JOIN users u ON u.id=s.user_id "
                "WHERE s.token_hash=? AND s.expires_at>? AND COALESCE(u.disabled,0)=0",
                (_token_hash(token), now),
            )
        if not rows:
            return None
        self._queue_session_touch(rows[0][5], now)
        return self.public(rows[0])

    def confirmed_session_revocation(
        self, access_token: str | None, refresh_token: str | None
    ) -> dict[str, str] | None:
        """Identify an explicitly revoked session without authenticating it."""
        if not (access_token or refresh_token) or not self._supports_refresh_schema():
            return None
        rows = (
            self.db.read_execute(
                "SELECT s.user_id,s.revoked_at,u.disabled "
                "FROM user_sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
                (_token_hash(access_token),),
            )
            if access_token
            else []
        )
        if not rows and refresh_token:
            rows = self.db.read_execute(
                "SELECT s.user_id,s.revoked_at,u.disabled FROM user_refresh_tokens r "
                "JOIN user_sessions s ON s.id=r.session_id AND s.user_id=r.user_id "
                "JOIN users u ON u.id=s.user_id WHERE r.token_hash=?",
                (_token_hash(refresh_token),),
            )
        if not rows:
            return None
        account_id, revoked_at, disabled = rows[0]
        if revoked_at is None and not disabled:
            return None
        identity = self.db.read_execute(
            "SELECT instance_id FROM offline_server WHERE id=1"
        )
        if not identity or not identity[0][0]:
            return None
        return {
            "code": "SESSION_REVOKED",
            "accountId": account_id,
            "serverInstanceId": identity[0][0],
        }

    def session_id_for_token(
        self, token: str | None, *, require_access: bool = True
    ) -> str | None:
        if not token:
            return None
        if self._supports_refresh_schema():
            expiry_column = "access_expires_at" if require_access else "expires_at"
            rows = self.db.read_execute(
                f"SELECT id FROM user_sessions WHERE token_hash=? AND {expiry_column}>? "
                "AND expires_at>? AND revoked_at IS NULL",
                (_token_hash(token), _iso(), _iso()),
            )
        else:
            rows = self.db.read_execute(
                "SELECT id FROM user_sessions WHERE token_hash=? AND expires_at>?",
                (_token_hash(token), _iso()),
            )
        return rows[0][0] if rows else None

    def session_is_valid(self, session_id: str, user_id: str) -> bool:
        if not session_id or not user_id:
            return False
        if self._supports_refresh_schema():
            return bool(
                self.db.read_execute(
                    "SELECT 1 FROM user_sessions WHERE id=? AND user_id=? "
                    "AND expires_at>? AND revoked_at IS NULL",
                    (session_id, user_id, _iso()),
                )
            )
        return bool(
            self.db.read_execute(
                "SELECT 1 FROM user_sessions WHERE id=? AND user_id=? AND expires_at>?",
                (session_id, user_id, _iso()),
            )
        )

    @staticmethod
    def _session_response(
        *,
        token: str,
        refresh_token: str,
        session_id: str,
        access_expires: datetime,
        refresh_expires: datetime,
        session_expires: datetime,
        now: datetime,
        user: dict,
    ) -> dict:
        return {
            "token": token,
            "expiresAt": _iso(access_expires),
            "expiresIn": max(1, int((access_expires - now).total_seconds())),
            "sessionId": session_id,
            "refreshToken": refresh_token,
            "refreshExpiresAt": _iso(refresh_expires),
            "refreshExpiresIn": max(1, int((refresh_expires - now).total_seconds())),
            "sessionExpiresAt": _iso(session_expires),
            "user": user,
        }

    def refresh_session(
        self,
        refresh_token: str,
        device_metadata: dict | None = None,
        ip_address: str | None = None,
        refresh_attempt_id: str | None = None,
    ) -> dict:
        del device_metadata, ip_address
        if not refresh_token or not self._supports_refresh_schema():
            raise RefreshTokenError("Refresh token is invalid.")
        if refresh_attempt_id is not None:
            try:
                refresh_attempt_id = str(uuid.UUID(refresh_attempt_id))
            except (ValueError, TypeError, AttributeError) as error:
                raise RefreshTokenError("Refresh attempt ID is invalid.") from error
        now = _now()
        now_iso = _iso(now)
        reused = False
        cached_response = None
        with self.db.transaction() as cursor:
            row = cursor.execute(
                "SELECT r.id,r.session_id,r.user_id,r.family_id,r.expires_at,r.used_at,r.revoked_at,"
                "s.expires_at,s.revoked_at,u.id,u.username,u.password,u.password_scheme,"
                "COALESCE(u.disabled,0),r.rotation_attempt_id,r.rotation_response_ciphertext "
                "FROM user_refresh_tokens r "
                "JOIN user_sessions s ON s.id=r.session_id "
                "JOIN users u ON u.id=r.user_id "
                "WHERE r.token_hash=?",
                (_token_hash(refresh_token),),
            ).fetchone()
            if row is None:
                raise RefreshTokenError("Refresh token is invalid.")
            if row[5] is not None:
                if refresh_attempt_id and refresh_attempt_id == row[14] and row[15]:
                    # A cached rotation is only recoverable while its session is
                    # still live. Replaying an idempotent response must not
                    # resurrect credentials after logout, family revocation,
                    # absolute expiry, or account disablement.
                    if (
                        row[6] is not None
                        or row[8] is not None
                        or row[13]
                        or row[4] <= now_iso
                        or row[7] <= now_iso
                    ):
                        raise RefreshTokenError("Refresh token is invalid.")
                    cached_response = _decode_refresh_response(row[15])
                else:
                    cursor.execute(
                        "UPDATE user_refresh_tokens SET revoked_at=? "
                        "WHERE family_id=? AND revoked_at IS NULL",
                        (now_iso, row[3]),
                    )
                    cursor.execute(
                        "UPDATE user_sessions SET revoked_at=? "
                        "WHERE id=? AND revoked_at IS NULL",
                        (now_iso, row[1]),
                    )
                    reused = True
            elif (
                row[6] is not None
                or row[8] is not None
                or row[13]
                or row[4] <= now_iso
                or row[7] <= now_iso
            ):
                raise RefreshTokenError("Refresh token is invalid.")
            else:
                access = secrets.token_urlsafe(48)
                replacement = secrets.token_urlsafe(48)
                replacement_id = str(uuid.uuid4())
                access_expires = now + timedelta(minutes=self.ACCESS_TOKEN_MINUTES)
                refresh_expires = now + timedelta(days=self.REFRESH_TOKEN_DAYS)
                cursor.execute(
                    "UPDATE user_refresh_tokens SET used_at=?,replaced_by_id=? WHERE id=? AND used_at IS NULL AND revoked_at IS NULL",
                    (now_iso, replacement_id, row[0]),
                )
                if cursor.rowcount != 1:
                    raise RefreshTokenError("Refresh token is invalid.")
                cursor.execute(
                    "UPDATE user_sessions SET token_hash=?,access_expires_at=?,last_seen_at=? "
                    "WHERE id=? AND revoked_at IS NULL",
                    (_token_hash(access), _iso(access_expires), now_iso, row[1]),
                )
                if cursor.rowcount != 1:
                    raise RefreshTokenError("Refresh token is invalid.")
                cursor.execute(
                    "INSERT INTO user_refresh_tokens(id,session_id,user_id,family_id,token_hash,created_at,expires_at,used_at,revoked_at,replaced_by_id) VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)",
                    (
                        replacement_id,
                        row[1],
                        row[2],
                        row[3],
                        _token_hash(replacement),
                        now_iso,
                        _iso(refresh_expires),
                    ),
                )
                user_row = row[9:14]
                user = self.public(user_row)
                response = self._session_response(
                    token=access,
                    refresh_token=replacement,
                    session_id=row[1],
                    access_expires=access_expires,
                    refresh_expires=refresh_expires,
                    session_expires=datetime.fromisoformat(row[7]),
                    now=now,
                    user=user,
                )
                if refresh_attempt_id:
                    cursor.execute(
                        "UPDATE user_refresh_tokens SET rotation_attempt_id=?,"
                        "rotation_response_ciphertext=? WHERE id=?",
                        (
                            refresh_attempt_id,
                            _encode_refresh_response(response),
                            row[0],
                        ),
                    )
        if cached_response is not None:
            return cached_response
        if reused:
            raise RefreshTokenError("Refresh token is invalid.")
        return response

    def upgrade_legacy_session(
        self,
        token: str,
        device_metadata: dict | None = None,
        ip_address: str | None = None,
    ) -> dict | None:
        del device_metadata, ip_address
        if not token or not self._supports_refresh_schema():
            return None
        now = _now()
        now_iso = _iso(now)
        with self.db.transaction() as cursor:
            row = cursor.execute(
                "SELECT s.id,s.user_id,s.expires_at,s.refresh_family_id,s.revoked_at,"
                "u.id,u.username,u.password,u.password_scheme,COALESCE(u.disabled,0) "
                "FROM user_sessions s JOIN users u ON u.id=s.user_id "
                "WHERE s.token_hash=? AND s.access_expires_at>? AND s.expires_at>?",
                (_token_hash(token), now_iso, now_iso),
            ).fetchone()
            if row is None or row[4] is not None or row[9]:
                return None
            if row[3] is not None:
                return None
            access = secrets.token_urlsafe(48)
            replacement = secrets.token_urlsafe(48)
            family_id = str(uuid.uuid4())
            refresh_id = str(uuid.uuid4())
            session_expires = now + timedelta(days=self.SESSION_DAYS)
            access_expires = now + timedelta(minutes=self.ACCESS_TOKEN_MINUTES)
            refresh_expires = now + timedelta(days=self.REFRESH_TOKEN_DAYS)
            cursor.execute(
                "UPDATE user_sessions SET token_hash=?,expires_at=?,access_expires_at=?,refresh_family_id=?,last_seen_at=? WHERE id=? AND revoked_at IS NULL",
                (
                    _token_hash(access),
                    _iso(session_expires),
                    _iso(access_expires),
                    family_id,
                    now_iso,
                    row[0],
                ),
            )
            if cursor.rowcount != 1:
                return None
            cursor.execute(
                "INSERT INTO user_refresh_tokens(id,session_id,user_id,family_id,token_hash,created_at,expires_at,used_at,revoked_at,replaced_by_id) VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL)",
                (
                    refresh_id,
                    row[0],
                    row[1],
                    family_id,
                    _token_hash(replacement),
                    now_iso,
                    _iso(refresh_expires),
                ),
            )
            user_row = row[5:10]
        user = self.public(user_row)
        return self._session_response(
            token=access,
            refresh_token=replacement,
            session_id=row[0],
            access_expires=access_expires,
            refresh_expires=refresh_expires,
            session_expires=session_expires,
            now=now,
            user=user,
        )

    @classmethod
    def _queue_session_touch(cls, session_id: str, seen_at: str) -> None:
        now = time.monotonic()
        with cls._session_touch_lock:
            if now < cls._session_touch_deadlines.get(session_id, 0):
                return
            cls._session_touch_deadlines[session_id] = now + 600
            cls._pending_session_touches[session_id] = seen_at
            if len(cls._pending_session_touches) > cls.MAX_PENDING_SESSION_TOUCHES:
                oldest = next(
                    (key for key in cls._pending_session_touches if key != session_id),
                    session_id,
                )
                cls._pending_session_touches.pop(oldest, None)
                cls._session_touch_deadlines.pop(oldest, None)

    @classmethod
    def _forget_session_ids(cls, session_ids) -> None:
        with cls._session_touch_lock:
            for session_id in session_ids:
                cls._pending_session_touches.pop(session_id, None)
                cls._session_touch_deadlines.pop(session_id, None)

    def _session_ids_for_user(self, user_id: str) -> list[str]:
        try:
            return [
                row[0]
                for row in self.db.read_execute(
                    "SELECT id FROM user_sessions WHERE user_id=?", (user_id,)
                )
            ]
        except Exception as error:
            # Keep account deletion/password workflows compatible with the
            # minimal pre-session databases used by migration/fixture code.
            if "no such table: user_sessions" in str(error):
                return []
            raise

    @classmethod
    def flush_session_activity(cls, limit: int = 100) -> int:
        with cls._session_touch_lock:
            pending = list(cls._pending_session_touches.items())[:limit]
            for session_id, _ in pending:
                cls._pending_session_touches.pop(session_id, None)
                cls._session_touch_deadlines.pop(session_id, None)
        if not pending:
            return 0
        db = Config().database
        try:
            with db.transaction() as cursor:
                cursor.executemany(
                    "UPDATE user_sessions SET last_seen_at=? WHERE id=?",
                    [(seen_at, session_id) for session_id, seen_at in pending],
                )
        except Exception:
            # Do not lose a touch when a maintenance transaction is briefly
            # unavailable.  The deadline is also restored so the next
            # authenticated request can enqueue it again.
            with cls._session_touch_lock:
                retry_at = time.monotonic() + 600
                for session_id, seen_at in pending:
                    cls._pending_session_touches.setdefault(session_id, seen_at)
                    cls._session_touch_deadlines.setdefault(session_id, retry_at)
            raise
        return len(pending)

    @classmethod
    def cleanup_expired_sessions(cls) -> int:
        db = Config().database
        expired = [
            row[0]
            for row in db.read_execute(
                "SELECT id FROM user_sessions WHERE expires_at<=?", (_iso(),)
            )
        ]
        if expired:
            db.execute("DELETE FROM user_sessions WHERE expires_at<=?", (_iso(),))
            cls._forget_session_ids(expired)
        try:
            db.execute("DELETE FROM user_refresh_tokens WHERE expires_at<=?", (_iso(),))
        except Exception as error:
            if "no such table: user_refresh_tokens" not in str(error):
                raise
        return len(expired)

    def revoke(self, token: str) -> None:
        rows = self.db.read_execute(
            "SELECT id FROM user_sessions WHERE token_hash=?", (_token_hash(token),)
        )
        supports_playback_leases = self._has_table("playback_access_leases")
        if self._supports_refresh_schema():
            now = _iso()
            with self.db.transaction() as cursor:
                if supports_playback_leases:
                    cursor.execute(
                        "UPDATE playback_access_leases SET revoked_at=? "
                        "WHERE auth_session_id IN (SELECT id FROM user_sessions WHERE token_hash=?) "
                        "AND revoked_at IS NULL",
                        (now, _token_hash(token)),
                    )
                cursor.execute(
                    "UPDATE user_sessions SET revoked_at=? WHERE token_hash=?",
                    (now, _token_hash(token)),
                )
                cursor.execute(
                    "UPDATE user_refresh_tokens SET revoked_at=? "
                    "WHERE session_id IN (SELECT id FROM user_sessions WHERE token_hash=?) "
                    "AND revoked_at IS NULL",
                    (now, _token_hash(token)),
                )
        else:
            with self.db.transaction() as cursor:
                if supports_playback_leases:
                    cursor.execute(
                        "UPDATE playback_access_leases SET revoked_at=? "
                        "WHERE auth_session_id IN (SELECT id FROM user_sessions WHERE token_hash=?) "
                        "AND revoked_at IS NULL",
                        (_iso(), _token_hash(token)),
                    )
                cursor.execute(
                    "DELETE FROM user_sessions WHERE token_hash=?",
                    (_token_hash(token),),
                )
        self._forget_session_ids(row[0] for row in rows)

    def revoke_user(self, user_id: str) -> None:
        rows = self.db.read_execute(
            "SELECT id FROM user_sessions WHERE user_id=?", (user_id,)
        )
        supports_playback_leases = self._has_table("playback_access_leases")
        if self._supports_refresh_schema():
            now = _iso()
            with self.db.transaction() as cursor:
                if supports_playback_leases:
                    cursor.execute(
                        "UPDATE playback_access_leases SET revoked_at=? "
                        "WHERE user_id=? AND revoked_at IS NULL",
                        (now, user_id),
                    )
                cursor.execute(
                    "UPDATE user_sessions SET revoked_at=? WHERE user_id=?",
                    (now, user_id),
                )
                cursor.execute(
                    "UPDATE user_refresh_tokens SET revoked_at=? "
                    "WHERE user_id=? AND revoked_at IS NULL",
                    (now, user_id),
                )
        else:
            with self.db.transaction() as cursor:
                if supports_playback_leases:
                    cursor.execute(
                        "UPDATE playback_access_leases SET revoked_at=? "
                        "WHERE user_id=? AND revoked_at IS NULL",
                        (_iso(), user_id),
                    )
                cursor.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
        self._forget_session_ids(row[0] for row in rows)

    def list(self) -> list[dict]:
        values = []
        for row in self.db.read_execute(
            "SELECT id,username,password,password_scheme,COALESCE(disabled,0),role "
            "FROM users ORDER BY username"
        ):
            value = self.public(row)
            value["role"] = row[5]
            value["libraryIds"] = self.library_ids(row[0])
            value["subtitlePermissions"] = self.subtitle_permissions(row[0])
            values.append(value)
        return values

    def set_password(
        self,
        user_id: str,
        password: str,
        *,
        actor_id: str | None = None,
        current_password: str | None = None,
    ) -> dict:
        if len(password) < 8 or not password.strip():
            raise ValueError("Use a nonblank password of at least 8 characters.")
        proof = self._management_proof(actor_id, current_password)
        if actor_id is not None and proof is None:
            raise PermissionError("Reauthentication is required.")
        hashed = password_hasher.hash(password)
        with self.db.transaction() as cursor:
            self._authorize_management(cursor, actor_id, user_id, proof)
            cursor.execute(
                "UPDATE users SET password=?,password_scheme='argon2id',disabled=0 WHERE id=?",
                (hashed, user_id),
            )
            if cursor.rowcount != 1:
                raise KeyError("User not found.")
            cursor.execute(
                "UPDATE legacy_admin_identities SET requires_password_reset=0 WHERE user_id=?",
                (user_id,),
            )
            self.revoke_user(user_id)
        return self.public(self._row(user_id=user_id, read_only=True))

    def change_password(
        self,
        user_id: str,
        current_password: str,
        new_password: str,
        confirm_new_password: str,
    ) -> None:
        if len(new_password) < 8 or not new_password.strip():
            raise ValueError("Use a nonblank password of at least 8 characters.")
        if new_password != confirm_new_password:
            raise ValueError("New passwords do not match.")

        row = self._row(user_id=user_id, read_only=True)
        if not row:
            raise KeyError("User not found.")
        stored, scheme = row[2:4]
        if not current_password or not verify_password(
            stored, scheme, current_password
        ):
            raise ValueError("Current password is incorrect.")

        password_hash = password_hasher.hash(new_password)
        session_ids = self._session_ids_for_user(user_id)
        with self.db.transaction() as cursor:
            cursor.execute(
                "UPDATE users SET password=?,password_scheme='argon2id',disabled=0 "
                "WHERE id=? AND password=? AND password_scheme=?",
                (password_hash, user_id, stored, scheme),
            )
            if cursor.rowcount != 1:
                raise ValueError("Current password is incorrect.")
            if self._supports_refresh_schema():
                revoked_at = _iso()
                cursor.execute(
                    "UPDATE user_sessions SET revoked_at=? WHERE user_id=?",
                    (revoked_at, user_id),
                )
                cursor.execute(
                    "UPDATE user_refresh_tokens SET revoked_at=? "
                    "WHERE user_id=? AND revoked_at IS NULL",
                    (revoked_at, user_id),
                )
            else:
                cursor.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
        self._forget_session_ids(session_ids)

    def set_disabled(
        self,
        user_id: str,
        disabled: bool,
        *,
        actor_id: str | None = None,
        current_password: str | None = None,
    ) -> dict:
        proof = self._management_proof(actor_id, current_password)
        with self.db.transaction() as cursor:
            self._authorize_management(cursor, actor_id, user_id, proof)
            if (
                not disabled
                and cursor.execute(
                    "SELECT 1 FROM legacy_admin_identities WHERE user_id=? AND requires_password_reset=1",
                    (user_id,),
                ).fetchone()
            ):
                raise ValueError("Reset this account's password before enabling it.")
            if not disabled:
                credential = cursor.execute(
                    "SELECT password,password_scheme FROM users WHERE id=? AND role='root'",
                    (user_id,),
                ).fetchone()
                if credential and not password_hash_is_supported(*credential):
                    raise ValueError(
                        "Reset this account's password before enabling it."
                    )
            cursor.execute(
                "UPDATE users SET disabled=? WHERE id=?", (int(disabled), user_id)
            )
            if cursor.rowcount != 1:
                raise KeyError("User not found.")
            if disabled:
                self.revoke_user(user_id)
        return self.public(self._row(user_id=user_id, read_only=True))

    def delete(
        self,
        user_id: str,
        *,
        actor_id: str | None = None,
        current_password: str | None = None,
    ) -> bool:
        from app.avatar import UserAvatarStore

        avatar_store = UserAvatarStore(self.db)
        avatar_record = avatar_store.record_for_cleanup(user_id)
        session_ids = self._session_ids_for_user(user_id)
        proof = self._management_proof(actor_id, current_password)
        with self.db.transaction() as cursor:
            self._authorize_management(cursor, actor_id, user_id, proof)
            cursor.execute("DELETE FROM users WHERE id=?", (user_id,))
            deleted = cursor.rowcount == 1
        if deleted:
            self._forget_session_ids(session_ids)
            avatar_store.remove_path_for_deleted_user(user_id, avatar_record)
        return deleted

    def library_ids(self, user_id: str) -> list[str]:
        return [
            row[0]
            for row in self.db.read_execute(
                "SELECT library_id FROM user_library_access WHERE user_id=? ORDER BY library_id",
                (user_id,),
            )
        ]

    def set_library_ids(
        self,
        user_id: str,
        library_ids: list[str],
        *,
        actor_id: str | None = None,
        current_password: str | None = None,
    ) -> list[str]:
        if not self._row(user_id=user_id):
            raise KeyError("User not found.")
        requested = list(dict.fromkeys(str(value) for value in library_ids))
        if requested:
            found = {
                row[0]
                for row in self.db.execute(
                    f"SELECT id FROM libraries WHERE id IN ({','.join('?' for _ in requested)})",
                    requested,
                )
            }
            if found != set(requested):
                raise ValueError("One or more libraries do not exist.")
        proof = self._management_proof(actor_id, current_password)
        with self.db.transaction() as cursor:
            self._authorize_management(cursor, actor_id, user_id, proof)
            cursor.execute(
                "DELETE FROM user_library_access WHERE user_id=?", (user_id,)
            )
            cursor.executemany(
                "INSERT INTO user_library_access(user_id,library_id,created_at) VALUES(?,?,?)",
                [(user_id, library_id, _iso()) for library_id in requested],
            )
        return self.library_ids(user_id)

    def set_role(
        self, user_id: str, role: str, *, actor_id: str, current_password: str
    ) -> str:
        if role not in {"member", "admin", "root"}:
            raise ValueError("Unknown account role.")
        proof = self._management_proof(actor_id, current_password)
        if proof is None:
            raise PermissionError("Reauthentication is required.")
        with self.db.transaction() as cursor:
            if self._authorize_management(cursor, actor_id, user_id, proof) != "root":
                raise PermissionError("Root administrator access is required.")
            if role == "root":
                credential = cursor.execute(
                    "SELECT password,password_scheme FROM users WHERE id=?", (user_id,)
                ).fetchone()
                if not password_hash_is_supported(*credential):
                    raise ValueError(
                        "Reset this account's password before assigning the root role."
                    )
            cursor.execute(
                "UPDATE users SET role=? WHERE id=? AND role<>?", (role, user_id, role)
            )
            if cursor.rowcount:
                self.revoke_user(user_id)
        return role

    @staticmethod
    def _require_consolidation_session(
        cursor, actor_id: str, session_token: str
    ) -> None:
        now = _iso()
        if (
            not session_token
            or not cursor.execute(
                "SELECT 1 FROM user_sessions WHERE user_id=? AND token_hash=? AND revoked_at IS NULL AND access_expires_at>? AND expires_at>?",
                (actor_id, _token_hash(session_token), now, now),
            ).fetchone()
        ):
            raise PermissionError("Administrator session is no longer valid.")

    def preview_legacy_consolidation(
        self,
        actor_id: str,
        current_password: str,
        target_username: str,
        target_password: str,
        session_token: str,
    ) -> dict:
        """Preview server-owned records without authorizing a transfer."""
        proof = self._management_proof(actor_id, current_password)
        target = self._row(username=target_username, read_only=True)
        if (
            not target
            or target[0] == actor_id
            or target[4]
            or not target_password.strip()
            or not verify_password(target[2], target[3], target_password)
        ):
            raise PermissionError("Could not verify the destination account.")
        if proof is None:
            raise PermissionError("Reauthentication is required.")
        tables = {
            "libraryGrants": "SELECT COUNT(*) FROM user_library_access WHERE user_id=?",
            "itemState": "SELECT COUNT(*) FROM user_item_state WHERE user_id=?",
            "playEvents": "SELECT COUNT(*) FROM user_play_events WHERE user_id=?",
            "playlists": "SELECT COUNT(*) FROM user_playlists WHERE user_id=?",
            "follows": "SELECT COUNT(*) FROM user_follow_targets WHERE user_id=?",
            "devices": "SELECT COUNT(*) FROM user_devices WHERE user_id=?",
            "offlineSelections": "SELECT COUNT(*) FROM offline_selections WHERE user_id=?",
            "assetReservations": "SELECT COUNT(*) FROM offline_asset_reservations WHERE user_id=?",
            "syncDevices": "SELECT COUNT(*) FROM account_sync_devices WHERE user_id=?",
            "syncFields": "SELECT COUNT(*) FROM account_sync_fields WHERE user_id=?",
            "sessions": "SELECT COUNT(*) FROM user_sessions WHERE user_id=?",
            "preferences": "SELECT COUNT(*) FROM account_preferences WHERE user_id=?",
            "avatars": "SELECT COUNT(*) FROM user_avatars WHERE user_id=?",
            "notifications": "SELECT COUNT(*) FROM notifications WHERE user_id=?",
        }
        with self.db.transaction() as cursor:
            self._require_consolidation_session(cursor, actor_id, session_token)
            if self._authorize_management(cursor, actor_id, actor_id, proof) != "root":
                raise PermissionError("Root administrator access is required.")
            if not cursor.execute(
                "SELECT 1 FROM legacy_admin_identities WHERE user_id=?", (actor_id,)
            ).fetchone():
                raise ValueError("Only an imported administrator can use this preview.")
            current = cursor.execute(
                "SELECT username,password,password_scheme,disabled,role FROM users WHERE id=?",
                (target[0],),
            ).fetchone()
            if not current or current != (target[1], target[2], target[3], 0, "member"):
                raise PermissionError("Could not verify the destination account.")
            source = cursor.execute(
                "SELECT username FROM users WHERE id=?", (actor_id,)
            ).fetchone()
            counts = {}
            for name, query in tables.items():
                counts[name] = {
                    "source": cursor.execute(query, (actor_id,)).fetchone()[0],
                    "destination": cursor.execute(query, (target[0],)).fetchone()[0],
                }
            overlaps = {
                "itemState": cursor.execute(
                    "SELECT COUNT(*) FROM user_item_state s JOIN user_item_state d ON d.entity_id=s.entity_id WHERE s.user_id=? AND d.user_id=?",
                    (actor_id, target[0]),
                ).fetchone()[0],
                "deviceKeys": cursor.execute(
                    "SELECT COUNT(*) FROM user_devices s JOIN user_devices d ON d.device_key=s.device_key WHERE s.user_id=? AND d.user_id=?",
                    (actor_id, target[0]),
                ).fetchone()[0],
                "libraryGrants": cursor.execute(
                    "SELECT COUNT(*) FROM user_library_access s JOIN user_library_access d ON d.library_id=s.library_id WHERE s.user_id=? AND d.user_id=?",
                    (actor_id, target[0]),
                ).fetchone()[0],
                "preferences": int(
                    bool(
                        counts["preferences"]["source"]
                        and counts["preferences"]["destination"]
                    )
                ),
                "avatars": int(
                    bool(
                        counts["avatars"]["source"] and counts["avatars"]["destination"]
                    )
                ),
            }
            source_only_library_ids = [
                row[0]
                for row in cursor.execute(
                    "SELECT s.library_id FROM user_library_access s "
                    "WHERE s.user_id=? AND NOT EXISTS "
                    "(SELECT 1 FROM user_library_access d WHERE d.user_id=? AND d.library_id=s.library_id) "
                    "ORDER BY s.library_id",
                    (actor_id, target[0]),
                ).fetchall()
            ]
        return {
            "version": 1,
            "transferAvailable": False,
            "source": {"id": actor_id, "username": source[0]},
            "destination": {"id": target[0], "username": target[1]},
            "serverRecords": counts,
            "serverRecordsComplete": False,
            "overlaps": overlaps,
            "sourceOnlyLibraryIds": source_only_library_ids,
            "currentRoles": {"source": "root", "destination": "member"},
            "deviceLocalData": "unknown",
        }

    @staticmethod
    def _consolidation_preparation(row: tuple) -> dict:
        (
            operation_id,
            request_id,
            server_id,
            source_id,
            destination_id,
            created,
            expires,
            cancelled,
        ) = row
        state = (
            "cancelled"
            if cancelled
            else ("expired" if expires <= _iso() else "preparing")
        )
        return {
            "version": 1,
            "operationId": operation_id,
            "requestId": request_id,
            "serverInstanceId": server_id,
            "sourceAccountId": source_id,
            "destinationAccountId": destination_id,
            "createdAt": created,
            "expiresAt": expires,
            "state": state,
            "transferAvailable": False,
            "clientAction": "none",
        }

    def prepare_legacy_consolidation(
        self,
        actor_id: str,
        current_password: str,
        target_username: str,
        target_password: str,
        request_id: str,
        session_token: str,
    ) -> dict:
        try:
            request_id = str(uuid.UUID(request_id))
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("A valid request ID is required.") from error
        proof = self._management_proof(actor_id, current_password)
        target = self._row(username=target_username, read_only=True)
        if (
            not target
            or target[0] == actor_id
            or target[4]
            or not target_password.strip()
            or not verify_password(target[2], target[3], target_password)
        ):
            raise PermissionError("Could not verify the destination account.")
        if proof is None:
            raise PermissionError("Reauthentication is required.")
        with self.db.transaction() as cursor:
            self._require_consolidation_session(cursor, actor_id, session_token)
            if self._authorize_management(cursor, actor_id, actor_id, proof) != "root":
                raise PermissionError("Root administrator access is required.")
            if not cursor.execute(
                "SELECT 1 FROM legacy_admin_identities WHERE user_id=?", (actor_id,)
            ).fetchone():
                raise ValueError(
                    "Only an imported administrator can prepare consolidation."
                )
            current = cursor.execute(
                "SELECT username,password,password_scheme,disabled,role FROM users WHERE id=?",
                (target[0],),
            ).fetchone()
            if not current or current != (target[1], target[2], target[3], 0, "member"):
                raise PermissionError("Could not verify the destination account.")
            server = cursor.execute(
                "SELECT instance_id FROM offline_server WHERE id=1"
            ).fetchone()
            if not server or not server[0]:
                raise ValueError("Server identity is unavailable.")
            row = cursor.execute(
                "SELECT id,request_id,server_id,source_id,destination_id,created_at,expires_at,cancelled_at "
                "FROM account_consolidation_preparations WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row:
                if row[3] != actor_id or row[4] != target[0]:
                    raise PermissionError("This request ID is unavailable.")
                if row[2] != server[0]:
                    raise ValueError(
                        "Server identity changed; start a new preparation."
                    )
                return self._consolidation_preparation(row)
            now = _iso()
            active = cursor.execute(
                "SELECT 1 FROM account_consolidation_preparations WHERE server_id=? AND cancelled_at IS NULL AND expires_at>? AND (source_id IN (?,?) OR destination_id IN (?,?)) LIMIT 1",
                (server[0], now, actor_id, target[0], actor_id, target[0]),
            ).fetchone()
            if active:
                raise ValueError("An account already has a pending preparation.")
            row = (
                str(uuid.uuid4()),
                request_id,
                server[0],
                actor_id,
                target[0],
                now,
                _iso(_now() + timedelta(hours=1)),
                None,
            )
            cursor.execute(
                "INSERT INTO account_consolidation_preparations(id,request_id,server_id,source_id,destination_id,created_at,expires_at,cancelled_at,server_scope_digest) VALUES(?,?,?,?,?,?,?,?,?)",
                (*row, server_scope_digest(cursor, actor_id, target[0])),
            )
            for participant in (actor_id, target[0]):
                epochs = cursor.execute(
                    "SELECT history_epoch,privacy_epoch FROM account_sync_epochs WHERE user_id=?",
                    (participant,),
                ).fetchone() or (0, 0)
                cursor.execute(
                    "INSERT INTO account_consolidation_epoch_snapshots(preparation_id,participant_id,history_epoch,privacy_epoch) VALUES(?,?,?,?)",
                    (row[0], participant, *epochs),
                )
                cursor.execute(
                    "INSERT INTO account_consolidation_sync_snapshots(preparation_id,participant_id,device_id,sequence) "
                    "SELECT ?,user_id,device_id,sequence FROM account_sync_devices WHERE user_id=?",
                    (row[0], participant),
                )
            return self._consolidation_preparation(row)

    def list_consolidation_preparations(self, user_id: str, session_token: str) -> dict:
        """List inert preparations only to a current participant on this server."""
        with self.db.transaction() as cursor:
            self._require_consolidation_session(cursor, user_id, session_token)
            server = cursor.execute(
                "SELECT instance_id FROM offline_server WHERE id=1"
            ).fetchone()
            if not server or not server[0]:
                raise ValueError("Server identity is unavailable.")
            rows = cursor.execute(
                "SELECT p.id,p.request_id,p.server_id,p.source_id,p.destination_id,p.created_at,p.expires_at,p.cancelled_at "
                "FROM account_consolidation_preparations p "
                "JOIN users s ON s.id=p.source_id AND s.role='root' AND s.disabled=0 "
                "JOIN users d ON d.id=p.destination_id AND d.role='member' AND d.disabled=0 "
                "JOIN legacy_admin_identities l ON l.user_id=s.id "
                "WHERE p.server_id=? AND (p.source_id=? OR p.destination_id=?) "
                "ORDER BY p.created_at DESC LIMIT 25",
                (server[0], user_id, user_id),
            ).fetchall()
            result = []
            for row in rows:
                item = self._consolidation_preparation(row)
                del item["requestId"]
                result.append(item)
        return {"version": 1, "preparations": result}

    def observe_consolidation_preparation(
        self, user_id: str, session_token: str, operation_id: str, protocol_version: int
    ) -> dict:
        """Record device observation only; this never authorizes a data move."""
        if type(protocol_version) is not int or protocol_version != 1:
            raise ValueError("Unsupported consolidation preparation version.")
        with self.db.transaction() as cursor:
            self._require_consolidation_session(cursor, user_id, session_token)
            row = cursor.execute(
                "SELECT p.source_id,p.destination_id,p.server_scope_digest FROM account_consolidation_preparations p "
                "JOIN offline_server o ON o.id=1 AND o.instance_id=p.server_id "
                "JOIN users s ON s.id=p.source_id AND s.role='root' AND s.disabled=0 "
                "JOIN users d ON d.id=p.destination_id AND d.role='member' AND d.disabled=0 "
                "JOIN legacy_admin_identities l ON l.user_id=s.id "
                "WHERE p.id=? AND (p.source_id=? OR p.destination_id=?) "
                "AND p.cancelled_at IS NULL AND p.expires_at>?",
                (operation_id, user_id, user_id, _iso()),
            ).fetchone()
            if not row:
                raise KeyError("Preparation not found.")
            source_id, destination_id, reviewed_scope = row
            for participant in (source_id, destination_id):
                snapshot = cursor.execute(
                    "SELECT history_epoch,privacy_epoch FROM account_consolidation_epoch_snapshots WHERE preparation_id=? AND participant_id=?",
                    (operation_id, participant),
                ).fetchone()
                current = cursor.execute(
                    "SELECT history_epoch,privacy_epoch FROM account_sync_epochs WHERE user_id=?",
                    (participant,),
                ).fetchone() or (0, 0)
                if snapshot is None or snapshot != current:
                    raise ValueError(
                        "Account privacy state changed; start a new preparation."
                    )
                sync_snapshot = cursor.execute(
                    "SELECT device_id,sequence FROM account_consolidation_sync_snapshots "
                    "WHERE preparation_id=? AND participant_id=? ORDER BY device_id",
                    (operation_id, participant),
                ).fetchall()
                sync_current = cursor.execute(
                    "SELECT device_id,sequence FROM account_sync_devices WHERE user_id=? ORDER BY device_id",
                    (participant,),
                ).fetchall()
                if sync_snapshot != sync_current:
                    raise ValueError(
                        "Account synchronization state changed; start a new preparation."
                    )
            if reviewed_scope != server_scope_digest(cursor, source_id, destination_id):
                raise ValueError(
                    "Account transfer scope changed; start a new preparation."
                )
            device = cursor.execute(
                "SELECT d.id,d.device_key FROM user_sessions s JOIN user_devices d ON d.id=s.device_id AND d.user_id=s.user_id "
                "WHERE s.user_id=? AND s.token_hash=?",
                (user_id, _token_hash(session_token)),
            ).fetchone()
            if (
                not device
                or not device[1]
                or str(device[1]).lower()
                in {"legacy", "browser-ephemeral", "browser-server"}
            ):
                raise ValueError("A registered device is required.")
            cursor.execute(
                "INSERT INTO account_consolidation_observations(preparation_id,participant_id,device_id,observed_at) "
                "VALUES(?,?,?,?) ON CONFLICT(preparation_id,participant_id,device_id) DO NOTHING",
                (operation_id, user_id, device[0], _iso()),
            )
        return {
            "version": 1,
            "operationId": operation_id,
            "observed": True,
            "transferAvailable": False,
            "clientAction": "none",
        }

    def cancel_legacy_consolidation(
        self,
        actor_id: str,
        current_password: str,
        operation_id: str,
        session_token: str,
    ) -> dict:
        proof = self._management_proof(actor_id, current_password)
        if proof is None:
            raise PermissionError("Reauthentication is required.")
        with self.db.transaction() as cursor:
            self._require_consolidation_session(cursor, actor_id, session_token)
            if self._authorize_management(cursor, actor_id, actor_id, proof) != "root":
                raise PermissionError("Root administrator access is required.")
            row = cursor.execute(
                "SELECT id,request_id,server_id,source_id,destination_id,created_at,expires_at,cancelled_at FROM account_consolidation_preparations WHERE id=? AND source_id=?",
                (operation_id, actor_id),
            ).fetchone()
            if not row:
                raise KeyError("Preparation not found.")
            if not row[7] and row[6] > _iso():
                cancelled = _iso()
                cursor.execute(
                    "UPDATE account_consolidation_preparations SET cancelled_at=? WHERE id=? AND source_id=?",
                    (cancelled, operation_id, actor_id),
                )
                row = (*row[:7], cancelled)
            return self._consolidation_preparation(row)

    def transfer_legacy_root(
        self,
        actor_id: str,
        current_password: str,
        target_username: str,
        target_password: str,
    ) -> str:
        """Move legacy root authority after proof of both separate accounts."""
        source_proof = self._management_proof(actor_id, current_password)
        target = self._row(username=target_username, read_only=True)
        if not target or target[0] == actor_id or target[4]:
            raise PermissionError("Could not verify the destination account.")
        if not target_password.strip() or not verify_password(
            target[2], target[3], target_password
        ):
            raise PermissionError("Could not verify the destination account.")
        if source_proof is None:
            raise PermissionError("Reauthentication is required.")
        with self.db.transaction() as cursor:
            if (
                self._authorize_management(cursor, actor_id, actor_id, source_proof)
                != "root"
            ):
                raise PermissionError("Root administrator access is required.")
            migrated = cursor.execute(
                "SELECT 1 FROM legacy_admin_identities WHERE user_id=?", (actor_id,)
            ).fetchone()
            if not migrated:
                raise ValueError(
                    "Only an imported administrator can use this transfer."
                )
            cursor.execute(
                "UPDATE users SET role='root' WHERE id=? AND username=? AND role='member' "
                "AND disabled=0 AND password=? AND password_scheme=?",
                target[:4],
            )
            if cursor.rowcount != 1:
                raise PermissionError("Could not verify the destination account.")
            cursor.execute("UPDATE users SET role='member' WHERE id=?", (actor_id,))
            self.revoke_user(target[0])
            self.revoke_user(actor_id)
        return target[1]
