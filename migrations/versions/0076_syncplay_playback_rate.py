import sqlalchemy as sa
from alembic import op

revision = "0076_syncplay_playback_rate"
down_revision = "0075_syncplay_member_connection"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "syncplay_groups",
        sa.Column("playback_rate", sa.Float(), nullable=False, server_default="1"),
    )


def downgrade():
    op.drop_column("syncplay_groups", "playback_rate")
