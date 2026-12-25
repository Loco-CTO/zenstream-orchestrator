"""Move legacy administrators into separate, durable user principals."""

import uuid

import sqlalchemy as sa
from alembic import op
from argon2 import Type, extract_parameters
from argon2.exceptions import InvalidHashError

revision = "0080_unified_accounts"
down_revision = "0079_provider_enablement"
branch_labels = None
depends_on = None


def _compatible_password(password, scheme):
    if (
        scheme not in {"argon2id", "argon2id-sha256"}
        or not isinstance(password, str)
        or not password.isascii()
        or not password.startswith("$argon2id$")
    ):
        return False
    try:
        parameters = extract_parameters(password)
    except (InvalidHashError, ValueError):
        return False
    return (
        parameters.type is Type.ID
        and parameters.version in {16, 19}
        and parameters.parallelism >= 1
        and parameters.time_cost >= 1
        and parameters.memory_cost >= 8 * parameters.parallelism
        and parameters.salt_len >= 8
        and parameters.hash_len >= 4
    )


def _available_name(username, reserved_names):
    name = username.strip()
    if name and name.casefold() not in reserved_names:
        return name
    stem = name or "account"
    suffix = "-admin"
    candidate = stem[: 64 - len(suffix)] + suffix
    number = 2
    while candidate.casefold() in reserved_names:
        suffix = f"-admin-{number}"
        candidate = stem[: 64 - len(suffix)] + suffix
        number += 1
    return candidate


def upgrade():
    connection = op.get_bind()
    # SQLite's legacy transaction mode does not automatically begin on DDL.
    # Start a write transaction before reading identities and altering tables.
    connection.exec_driver_sql(
        "UPDATE schema_metadata SET value=value WHERE key='generation'"
    )
    admins = connection.exec_driver_sql(
        "SELECT username,password,password_scheme,is_root,disabled "
        "FROM admins ORDER BY username COLLATE BINARY"
    ).all()
    compatible = {
        username: _compatible_password(password, scheme)
        for username, password, scheme, _, _ in admins
    }
    if admins and not any(
        is_root and not disabled and compatible[username]
        for username, _, _, is_root, disabled in admins
    ):
        raise RuntimeError(
            "No enabled root administrator has a supported credential. "
            "Recover the root account on the previous server version before upgrading."
        )

    op.execute(
        "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'member' "
        "CHECK(role IN ('member','admin','root'))"
    )
    op.execute(
        """CREATE TABLE legacy_admin_identities (
            username TEXT PRIMARY KEY NOT NULL,
            user_id TEXT UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            requires_password_reset INTEGER NOT NULL CHECK(requires_password_reset IN (0,1))
        )"""
    )

    reserved_names = {
        username.strip().casefold()
        for (username,) in connection.exec_driver_sql("SELECT username FROM users")
    }
    # Reserve unchanged names first. A collision alias must never displace a
    # different legacy administrator who already owns that exact name.
    unchanged = {}
    for username, *_ in admins:
        name = username.strip()
        if name and name.casefold() not in reserved_names:
            unchanged[username] = name
            reserved_names.add(name.casefold())

    insert_account = sa.text(
        "INSERT INTO users(id,username,password,password_scheme,role,disabled) "
        "VALUES(:id,:username,:password,:scheme,:role,:disabled)"
    )
    insert_mapping = sa.text(
        "INSERT INTO legacy_admin_identities(username,user_id,requires_password_reset) "
        "VALUES(:legacy,:id,:reset)"
    )
    for username, password, scheme, is_root, disabled in admins:
        name = unchanged.get(username) or _available_name(username, reserved_names)
        reserved_names.add(name.casefold())
        account_id = str(uuid.uuid4())
        requires_reset = not compatible[username]
        connection.execute(
            insert_account,
            {
                "id": account_id,
                "username": name,
                "password": password,
                "scheme": scheme,
                "role": "root" if is_root else "admin",
                "disabled": int(bool(disabled) or requires_reset),
            },
        )
        connection.execute(
            insert_mapping,
            {"legacy": username, "id": account_id, "reset": int(requires_reset)},
        )

    # Legacy admin tokens have no device or refresh family. They are revoked
    # during the cutover; media sessions already belong to stable user IDs.
    op.drop_table("admin_sessions")
    op.drop_table("admins")
    op.execute("CREATE INDEX idx_users_role ON users(role)")
    op.execute(
        """CREATE TRIGGER retain_enabled_root_on_update
        BEFORE UPDATE OF role, disabled ON users
        WHEN OLD.role='root' AND OLD.disabled=0
            AND (NEW.role<>'root' OR NEW.disabled<>0)
            AND NOT EXISTS(
                SELECT 1 FROM users WHERE role='root' AND disabled=0 AND id<>OLD.id
            )
        BEGIN
            SELECT RAISE(ABORT, 'Keep at least one enabled root administrator.');
        END"""
    )
    op.execute(
        """CREATE TRIGGER retain_enabled_root_on_delete
        BEFORE DELETE ON users
        WHEN OLD.role='root' AND OLD.disabled=0
            AND NOT EXISTS(
                SELECT 1 FROM users WHERE role='root' AND disabled=0 AND id<>OLD.id
            )
        BEGIN
            SELECT RAISE(ABORT, 'Keep at least one enabled root administrator.');
        END"""
    )


def downgrade():
    raise RuntimeError(
        "Restore the pre-upgrade database backup to return to separate accounts. "
        "Changes made on the upgraded server are retained only in its database."
    )
