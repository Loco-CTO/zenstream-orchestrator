"""Persist immutable consolidation reviews and participant approvals."""

import sqlalchemy as sa
from alembic import op

revision = "0087_consolidation_reviews"
down_revision = "0086_consolidation_scope"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "account_consolidation_reviews",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "preparation_id",
            sa.Text(),
            sa.ForeignKey("account_consolidation_preparations.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("document", sa.Text(), nullable=False),
    )
    op.create_table(
        "account_consolidation_approvals",
        sa.Column(
            "review_id",
            sa.Text(),
            sa.ForeignKey("account_consolidation_reviews.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("participant_id", sa.Text(), primary_key=True),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
    )
    op.create_table(
        "account_consolidation_receipts",
        sa.Column("preparation_id", sa.Text(), primary_key=True),
        sa.Column("review_id", sa.Text(), nullable=False, unique=True),
        sa.Column("source_id", sa.Text(), nullable=False, unique=True),
        sa.Column("destination_id", sa.Text(), nullable=False),
        sa.Column("server_id", sa.Text(), nullable=False),
        sa.Column("committed_at", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
    )
    op.create_table(
        "account_consolidation_desktop_bindings",
        sa.Column(
            "participant_id",
            sa.Text(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("device_id", sa.Text(), primary_key=True),
        sa.Column("sync_id", sa.Text(), nullable=False),
        sa.Column("server_id", sa.Text(), nullable=False),
        sa.UniqueConstraint("participant_id", "sync_id"),
    )
    op.create_table(
        "account_consolidation_native_stages",
        sa.Column(
            "preparation_id",
            sa.Text(),
            sa.ForeignKey("account_consolidation_preparations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("participant_id", sa.Text(), primary_key=True),
        sa.Column("device_id", sa.Text(), primary_key=True),
        sa.Column("device_key", sa.Text(), nullable=False),
        sa.Column("sync_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("receipt_id", sa.Text()),
        sa.Column("stage_document", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
    )
    op.create_table(
        "account_consolidation_native_receipts",
        sa.Column(
            "preparation_id",
            sa.Text(),
            sa.ForeignKey("account_consolidation_receipts.preparation_id"),
            primary_key=True,
        ),
        sa.Column("destination_device_id", sa.Text(), primary_key=True),
        sa.Column("secret_hash", sa.Text(), nullable=False),
        sa.Column("document", sa.Text(), nullable=False),
    )


def downgrade():
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM account_consolidation_receipts LIMIT 1"))
        .first()
    ):
        raise RuntimeError(
            "Restore a pre-transfer backup to roll back account consolidation."
        )
    op.drop_table("account_consolidation_native_receipts")
    op.drop_table("account_consolidation_native_stages")
    op.drop_table("account_consolidation_desktop_bindings")
    op.drop_table("account_consolidation_receipts")
    op.drop_table("account_consolidation_approvals")
    op.drop_table("account_consolidation_reviews")
