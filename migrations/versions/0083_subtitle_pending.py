"""Track uncertain asynchronous subtitle writes.

This follows the reconciled subtitle-permissions migration.
"""

import sqlalchemy as sa
from alembic import op

revision = "0083_subtitle_pending"
down_revision = "0082_subtitle_permissions"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "subtitle_pending_writes",
        sa.Column("destination", sa.Text(), primary_key=True),
        sa.Column("operation_id", sa.Text(), nullable=False, unique=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("metadata", sa.Text(), nullable=False, server_default="{}"),
        sa.CheckConstraint("kind IN ('upload', 'download')"),
        sa.CheckConstraint("state IN ('reserved', 'submitted')"),
    )
    op.create_table(
        "subtitle_write_history",
        sa.Column("operation_id", sa.Text(), primary_key=True),
        sa.Column("entity_id", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Integer(), nullable=False),
        sa.CheckConstraint("outcome IN ('unconfirmed', 'failed')"),
    )


def downgrade():
    op.drop_table("subtitle_write_history")
    op.drop_table("subtitle_pending_writes")
