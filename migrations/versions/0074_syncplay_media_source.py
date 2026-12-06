import sqlalchemy as sa
from alembic import op

revision = "0074_syncplay_media_source"
down_revision = "0073_hls_viewer_lease"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("syncplay_groups", sa.Column("media_source_id", sa.Text()))
    op.add_column("syncplay_groups", sa.Column("media_source_revision", sa.Text()))


def downgrade():
    with op.batch_alter_table("syncplay_groups") as batch:
        batch.drop_column("media_source_revision")
        batch.drop_column("media_source_id")
