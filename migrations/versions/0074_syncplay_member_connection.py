import sqlalchemy as sa
from alembic import op

revision = "0074_syncplay_member_connection"
down_revision = "0073_hls_viewer_lease"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "syncplay_members",
        sa.Column(
            "disconnected", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade():
    op.drop_column("syncplay_members", "disconnected")
