import sqlalchemy as sa
from alembic import op

revision = "0073_hls_viewer_lease"
down_revision = "0072_legacy_password_hashes"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("playback_access_leases", sa.Column("viewer_session_id", sa.Text()))
    op.add_column("playback_viewer_sessions", sa.Column("tracking_mode", sa.Text()))


def downgrade():
    op.drop_column("playback_viewer_sessions", "tracking_mode")
    op.drop_column("playback_access_leases", "viewer_session_id")
