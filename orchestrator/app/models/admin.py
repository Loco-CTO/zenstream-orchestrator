"""Administration of role-bearing media accounts and their browser sessions."""

import sqlite3
import uuid

from app.config import Config
from app.models.account import Account
from app.passwords import password_hasher

ADMIN_SESSION_COOKIE = "__Host-zenstream-admin"
LEGACY_ADMIN_SESSION_COOKIE = "zenstream-admin-session"


class Admin:
    """Keep administrator-facing account operations on the shared users table."""

    def __init__(self, username: str, accounts: Account | None = None):
        self.username = username
        self.accounts = accounts if accounts is not None else Account(Config().database)

    @staticmethod
    def hash_password(password: str) -> str:
        return password_hasher.hash(password)

    def login_session(
        self,
        password: str,
        *,
        legacy_username: bool = False,
        supports_refresh: bool = True,
        ip_address: str | None = None,
    ) -> tuple[dict, dict] | None:
        username = self.username
        if legacy_username:
            rows = self.accounts.db.read_execute(
                "SELECT u.username FROM legacy_admin_identities old "
                "JOIN users u ON u.id=old.user_id WHERE old.username=?",
                (username,),
            )
            if not rows:
                return None
            username = rows[0][0]
        verified = self.accounts._authenticate_password_row(username, password)
        if not verified:
            return None
        user_id, _, credential, scheme, _ = verified
        with self.accounts.db.transaction() as cursor:
            active = cursor.execute(
                "SELECT 1 FROM users WHERE id=? AND disabled=0 "
                "AND role IN ('admin','root') AND password=? AND password_scheme=?",
                (user_id, credential, scheme),
            ).fetchone()
            if not active:
                return None
            session = self.accounts.create_session(
                user_id, ip_address=ip_address, supports_refresh=supports_refresh
            )
        return self.accounts.public(verified), session

    def login(self, password: str) -> str | bool:
        """Compatibility for direct/token-based internal callers."""
        authenticated = self.login_session(password, supports_refresh=False)
        return authenticated[1]["token"] if authenticated else False

    @classmethod
    def from_token(cls, token: str | None) -> "Admin | None":
        accounts = Account(Config().database)
        account = accounts.authenticate_token(token)
        if account and accounts.role_for_user(account["id"]) in {"admin", "root"}:
            return cls(account["username"], accounts)
        return None

    def authenticate(self, token: str) -> bool:
        account = self.accounts.authenticate_token(token)
        return bool(
            account
            and account["username"] == self.username
            and self.accounts.role_for_user(account["id"]) in {"admin", "root"}
        )

    def profile(self) -> dict | None:
        rows = self.accounts.db.read_execute(
            "SELECT id, username, role, disabled, EXISTS("
            "SELECT 1 FROM legacy_admin_identities WHERE user_id=users.id"
            ") FROM users WHERE username=? AND role IN ('admin','root')",
            (self.username,),
        )
        if not rows:
            return None
        user_id, username, role, disabled, imported = rows[0]
        return {
            "id": user_id,
            "username": username,
            "is_root": role == "root",
            "disabled": bool(disabled),
            "legacy_imported": bool(imported),
        }

    def list_accounts(self) -> list[dict]:
        return [
            {
                "id": row[0],
                "username": row[1],
                "is_root": row[2] == "root",
                "disabled": bool(row[3]),
            }
            for row in self.accounts.db.read_execute(
                "SELECT id, username, role, disabled FROM users "
                "WHERE role IN ('admin','root') ORDER BY username"
            )
        ]

    def create(self, username: str, password: str, current_password: str) -> bool:
        actor = self.profile()
        if not actor:
            raise PermissionError("Root administrator access is required.")
        username = username.strip()
        if not username or len(password) < 8 or not password.strip():
            return False
        actor_id = actor["id"]
        proof = self.accounts._management_proof(actor_id, current_password)
        if proof is None:
            raise PermissionError("Reauthentication is required.")
        hashed = self.hash_password(password)
        try:
            with self.accounts.db.transaction() as cursor:
                if (
                    self.accounts._authorize_management(
                        cursor, actor_id, actor_id, proof
                    )
                    != "root"
                ):
                    raise PermissionError("Root administrator access is required.")
                cursor.execute(
                    "INSERT INTO users(id,username,password,password_scheme,role,disabled) "
                    "VALUES(?,?,?,'argon2id','admin',0)",
                    (str(uuid.uuid4()), username, hashed),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def update_profile(
        self,
        new_username: str | None,
        new_password: str | None,
        current_token: str,
        current_password: str,
    ) -> dict:
        actor = self.accounts.authenticate_token(current_token)
        if not actor or actor["username"] != self.username:
            raise PermissionError("Authentication required.")
        target = (new_username or self.username).strip()
        if not target:
            raise ValueError("Username cannot be empty.")
        if new_password is not None and (
            len(new_password) < 8 or not new_password.strip()
        ):
            raise ValueError("Use a nonblank password of at least 8 characters.")
        user_id = actor["id"]
        proof = self.accounts._management_proof(user_id, current_password)
        if proof is None:
            raise PermissionError("Reauthentication is required.")
        current_hash, current_scheme = proof
        new_hash = (
            self.hash_password(new_password)
            if new_password is not None
            else current_hash
        )
        scheme = "argon2id" if new_password is not None else current_scheme
        try:
            with self.accounts.db.transaction() as cursor:
                cursor.execute(
                    "UPDATE users SET username=?,password=?,password_scheme=? "
                    "WHERE id=? AND disabled=0 AND role IN ('admin','root') "
                    "AND password=? AND password_scheme=?",
                    (target, new_hash, scheme, user_id, current_hash, current_scheme),
                )
                if cursor.rowcount != 1:
                    raise PermissionError(
                        "Administrator account changed. Sign in again."
                    )
                if new_password is not None:
                    self.accounts.revoke_user(user_id)
        except sqlite3.IntegrityError as error:
            raise ValueError("Username is already in use.") from error
        return {"username": target}
