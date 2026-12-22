"""Only a verified new installation may enter setup."""

from alembic import op

revision = "0078_server_setup"
down_revision = "0077_server_settings"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE IF NOT EXISTS server_setup (
        id INTEGER PRIMARY KEY CHECK(id=1) REFERENCES server_installation(id),
        state TEXT NOT NULL CHECK(state IN ('unclaimed','configuring','ready')),
        step TEXT NOT NULL CHECK(step IN ('administrator','library','review','complete')),
        code_hash TEXT,
        expires_at INTEGER,
        completed_at TEXT
    )""")
    if op.get_context().config.attributes.get("fresh_installation", False):
        op.execute(
            "INSERT OR IGNORE INTO server_setup(id,state,step) VALUES(1,'unclaimed','administrator')"
        )
    else:
        op.execute(
            "INSERT OR IGNORE INTO server_setup(id,state,step,completed_at) VALUES(1,'ready','complete',CURRENT_TIMESTAMP)"
        )


def downgrade():
    op.drop_table("server_setup")
