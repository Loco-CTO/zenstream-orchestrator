"""Retain the provisional subtitle revision as a compatibility branch."""

import sqlalchemy as sa
from alembic import op

revision = "0081_subtitle_permissions"
down_revision = "0080_unified_accounts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "user_subtitle_permissions",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("allow_upload", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "allow_replacement", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.CheckConstraint(
            "allow_upload IN (0,1) AND allow_replacement IN (0,1) AND allow_replacement <= allow_upload",
            name="ck_subtitle_permissions",
        ),
    )


def downgrade():
    # Keep the legacy table while downgrading to this revision; remove it only
    # when this branch itself is downgraded to 0080.
    op.drop_table("user_subtitle_permissions")
