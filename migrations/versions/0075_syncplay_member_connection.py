import sqlalchemy as sa
from alembic import op

revision = "0075_syncplay_member_connection"
down_revision = "0074_syncplay_media_source"
branch_labels = None
depends_on = None


def upgrade():
    """Add a connection flag to the SyncPlay member records."""
    op.add_column(
        "syncplay_members",
        sa.Column(
            "disconnected", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade():
    """Remove the stored SyncPlay member connection flag."""
    op.drop_column("syncplay_members", "disconnected")
