"""Record non-mutating account consolidation preparation requests."""

import sqlalchemy as sa
from alembic import op

revision = "0081_consolidation_prepare"
down_revision = "0080_unified_accounts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "account_consolidation_preparations",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("request_id", sa.Text(), nullable=False, unique=True),
        sa.Column("server_id", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("destination_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("cancelled_at", sa.Text()),
        sa.CheckConstraint(
            "source_id <> destination_id", name="ck_consolidation_distinct_accounts"
        ),
    )
    op.create_table(
        "account_consolidation_observations",
        sa.Column(
            "preparation_id",
            sa.Text(),
            sa.ForeignKey("account_consolidation_preparations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("participant_id", sa.Text(), primary_key=True),
        sa.Column("device_id", sa.Text(), primary_key=True),
        sa.Column("observed_at", sa.Text(), nullable=False),
    )
    op.create_table(
        "account_consolidation_epoch_snapshots",
        sa.Column(
            "preparation_id",
            sa.Text(),
            sa.ForeignKey("account_consolidation_preparations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("participant_id", sa.Text(), primary_key=True),
        sa.Column("history_epoch", sa.Integer(), nullable=False),
        sa.Column("privacy_epoch", sa.Integer(), nullable=False),
    )
    op.create_table(
        "account_consolidation_sync_snapshots",
        sa.Column(
            "preparation_id",
            sa.Text(),
            sa.ForeignKey("account_consolidation_preparations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("participant_id", sa.Text(), primary_key=True),
        sa.Column("device_id", sa.Text(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
    )


def downgrade():
    # Preparations cannot transfer data or authorize a client-side move.
    op.drop_table("account_consolidation_sync_snapshots")
    op.drop_table("account_consolidation_epoch_snapshots")
    op.drop_table("account_consolidation_observations")
    op.drop_table("account_consolidation_preparations")
