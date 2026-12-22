"""Keep existing offline_server.instance_id as the only server identity."""

from alembic import op

revision = "0077_server_settings"
down_revision = "0076_syncplay_playback_rate"
branch_labels = None
depends_on = None


def upgrade():
    # SQLite can commit DDL separately from the Alembic version update.
    op.execute("""CREATE TABLE IF NOT EXISTS server_installation (
        id INTEGER PRIMARY KEY CHECK (id = 1) REFERENCES offline_server(id),
        revision INTEGER NOT NULL DEFAULT 0,
        imported_at TEXT,
        updated_at TEXT,
        updated_by TEXT
    )""")
    op.execute("INSERT OR IGNORE INTO server_installation(id) VALUES (1)")
    op.execute("""CREATE TABLE IF NOT EXISTS server_settings (
        key TEXT PRIMARY KEY NOT NULL,
        value_json TEXT NOT NULL
    )""")


def downgrade():
    op.drop_table("server_settings")
    op.drop_table("server_installation")
