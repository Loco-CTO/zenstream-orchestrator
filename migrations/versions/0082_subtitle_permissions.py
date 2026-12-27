"""Store explicit, default-disabled subtitle upload permissions."""

import sqlalchemy as sa
from alembic import op

revision = "0082_subtitle_permissions"

down_revision = ("0081_consolidation_prepare", "0081_subtitle_permissions")
branch_labels = None
depends_on = None


def upgrade():
    # A provisional RC4 database may already have applied the old subtitle
    # revision. Reuse it only when its schema matches the original migration.
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("user_subtitle_permissions"):
        columns = {
            c["name"]: c for c in inspector.get_columns("user_subtitle_permissions")
        }
        primary = inspector.get_pk_constraint("user_subtitle_permissions")
        foreign = inspector.get_foreign_keys("user_subtitle_permissions")
        checks = inspector.get_check_constraints("user_subtitle_permissions")
        check_sql = {"".join(c["sqltext"].lower().split()) for c in checks}
        expected_check = "allow_uploadin(0,1)andallow_replacementin(0,1)andallow_replacement<=allow_upload"
        if (
            set(columns) != {"user_id", "allow_upload", "allow_replacement"}
            or primary.get("constrained_columns") != ["user_id"]
            or any(columns[name].get("nullable") for name in columns)
            or not isinstance(columns["user_id"]["type"], sa.Text)
            or any(
                not isinstance(columns[name]["type"], sa.Integer)
                for name in ("allow_upload", "allow_replacement")
            )
            or any(
                str(columns[name].get("default")).strip("'\"()") != "0"
                for name in ("allow_upload", "allow_replacement")
            )
            or not any(
                f.get("constrained_columns") == ["user_id"]
                and f.get("referred_table") == "users"
                and f.get("referred_columns") == ["id"]
                and str(f.get("options", {}).get("ondelete", "")).upper() == "CASCADE"
                for f in foreign
            )
            or expected_check not in check_sql
        ):
            raise RuntimeError("Existing subtitle permissions schema is incompatible")
        return
    raise RuntimeError("Existing subtitle permissions schema is incompatible")


def downgrade():
    # The legacy parent revision requires this table. Its own downgrade removes it.
    pass
