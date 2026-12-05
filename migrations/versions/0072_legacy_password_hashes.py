import re

import sqlalchemy as sa
from alembic import op
from argon2 import PasswordHasher

revision = "0072_legacy_password_hashes"
down_revision = "0071_watcher_move_groups"
branch_labels = None
depends_on = None

admins = sa.table(
    "admins", sa.column("username"), sa.column("password"), sa.column("password_scheme")
)
users = sa.table(
    "users", sa.column("id"), sa.column("password"), sa.column("password_scheme")
)
WRAPPED_SCHEME = "argon2id-sha256"


def upgrade():
    connection = op.get_bind()
    connection.exec_driver_sql("PRAGMA secure_delete=ON")
    hasher = PasswordHasher()
    for accounts, key in ((admins, admins.c.username), (users, users.c.id)):
        legacy = sa.or_(
            accounts.c.password_scheme.in_(("sha256", "")),
            accounts.c.password_scheme.is_(None),
        )
        rows = connection.execute(sa.select(key, accounts.c.password).where(legacy))
        for account_id, digest in rows.fetchall():
            # The old verifier could only match a lowercase SHA-256 hex digest.
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                continue
            connection.execute(
                accounts.update()
                .where(key == account_id, legacy)
                .values(password=hasher.hash(digest), password_scheme=WRAPPED_SCHEME)
            )


def downgrade():
    connection = op.get_bind()
    for accounts in (admins, users):
        wrapped = sa.select(sa.literal(1)).where(
            accounts.c.password_scheme == WRAPPED_SCHEME
        )
        if connection.scalar(sa.select(wrapped.exists())):
            raise RuntimeError(
                "Cannot downgrade while migrated passwords remain. "
                "Have affected accounts sign in or reset their passwords first."
            )
