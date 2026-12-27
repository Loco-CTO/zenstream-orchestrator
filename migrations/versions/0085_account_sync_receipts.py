"""Persist offline sync receipts and invitation revocation history."""

import sqlalchemy as sa
from alembic import op

revision = "0085_account_sync_receipts"
down_revision = "0084_legacy_0083_repair"
branch_labels = None
depends_on = None


def upgrade():
    columns = {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns("invites")
    }
    if "revoked_at" not in columns:
        op.add_column("invites", sa.Column("revoked_at", sa.Text(), nullable=True))

    op.create_table(
        "account_sync_receipts",
        sa.Column("user_id", sa.Text(), primary_key=True),
        sa.Column("device_id", sa.Text(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), primary_key=True),
        sa.Column("operation_id", sa.Text(), nullable=False),
        sa.Column("content_digest", sa.Text(), nullable=False),
        sa.Column("digest_version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id", "device_id"],
            ["account_sync_devices.user_id", "account_sync_devices.device_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("sequence > 0", name="ck_sync_receipt_sequence"),
        sa.CheckConstraint("digest_version = 1", name="ck_sync_receipt_version"),
        sa.CheckConstraint(
            "length(content_digest) = 64 AND content_digest NOT GLOB '*[^0-9a-f]*'",
            name="ck_sync_receipt_digest",
        ),
    )


def downgrade():
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM account_sync_receipts LIMIT 1"))
        .first()
    ):
        raise RuntimeError(
            "Cannot discard sync receipts; restore a verified backup instead."
        )
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM invites WHERE revoked_at IS NOT NULL LIMIT 1"))
        .first()
    ):
        raise RuntimeError(
            "Cannot discard invitation revocation history; restore a verified backup instead."
        )
    op.drop_table("account_sync_receipts")
    op.drop_column("invites", "revoked_at")
