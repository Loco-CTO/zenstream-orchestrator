import sqlalchemy as sa
from alembic import op

revision = "0071_watcher_move_groups"
down_revision = "0070_discord_webhooks"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("library_reconcile_targets", sa.Column("move_group", sa.Text()))
    op.add_column("library_reconcile_targets", sa.Column("move_started_at", sa.Float()))


def downgrade():
    op.drop_column("library_reconcile_targets", "move_started_at")
    op.drop_column("library_reconcile_targets", "move_group")
