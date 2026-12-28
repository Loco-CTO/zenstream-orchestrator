"""Remove obsolete administrator username mappings."""

import sqlalchemy as sa
from alembic import op

revision = "0088_remove_legacy_admin_mapping"
down_revision = "0087_consolidation_reviews"
branch_labels = None
depends_on = None


def upgrade():
    # Keep accounts with unusable credentials disabled.
    op.execute(
        "UPDATE users SET disabled=1 WHERE id IN "
        "(SELECT user_id FROM legacy_admin_identities WHERE requires_password_reset=1)"
    )
    op.drop_table("legacy_admin_identities")


def downgrade():
    # Aliases cannot be reconstructed. Restore a pre-upgrade backup if required.
    op.create_table(
        "legacy_admin_identities",
        sa.Column("username", sa.Text(), primary_key=True, nullable=False),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("requires_password_reset", sa.Integer(), nullable=False),
        sa.CheckConstraint("requires_password_reset IN (0,1)"),
    )
