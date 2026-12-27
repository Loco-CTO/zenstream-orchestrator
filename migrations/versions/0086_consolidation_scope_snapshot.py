"""Detect changes to server-owned consolidation records after preparation."""

import sqlalchemy as sa
from alembic import op

revision = "0086_consolidation_scope"
down_revision = "0085_account_sync_receipts"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "account_consolidation_preparations",
        sa.Column("server_scope_digest", sa.Text(), nullable=True),
    )


def downgrade():
    op.drop_column("account_consolidation_preparations", "server_scope_digest")
