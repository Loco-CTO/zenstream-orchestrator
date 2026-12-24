"""Move legacy per-capability switches into the bundled provider registry."""

import json
import os

import sqlalchemy as sa
from alembic import op

revision = "0079_provider_enablement"
down_revision = "0078_server_setup"
branch_labels = None
depends_on = None

LEGACY_ARTWORK = "artist_artwork_provider_settings"
REVIEW = "provider.review.utaitedb"


def _read_json(connection, table, column, key):
    value = connection.execute(
        sa.text(f"SELECT {column} FROM {table} WHERE key=:key"), {"key": key}
    ).scalar()
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return None


def _insert(connection, key, enabled):
    connection.execute(
        sa.text(
            "INSERT OR IGNORE INTO metadata_settings(key,value,updated_at) "
            "VALUES(:key,:value,CURRENT_TIMESTAMP)"
        ),
        {"key": key, "value": "true" if enabled else "false"},
    )


def upgrade():
    if op.get_context().config.attributes.get("fresh_installation", False):
        return
    connection = op.get_bind()
    artwork = _read_json(connection, "metadata_settings", "value", LEGACY_ARTWORK)
    artwork = artwork if isinstance(artwork, dict) else {}
    portraits = artwork.get("utaitedb") is True
    text_override = os.getenv("ZENSTREAM_UTAITE_METADATA")
    text = (
        text_override.strip() == "1"
        if text_override is not None
        else _read_json(connection, "server_settings", "value_json", "utaiteMetadata")
        is True
    )
    lyrics_override = os.getenv("ZENSTREAM_NETEASE_LYRICS")
    lyrics = (
        lyrics_override.strip().lower() in {"1", "true", "yes", "on"}
        if lyrics_override is not None
        else _read_json(connection, "server_settings", "value_json", "neteaseLyrics")
        is True
    )

    _insert(connection, "provider.enabled.deezer", artwork.get("deezer") is True)
    _insert(connection, "provider.enabled.netease", lyrics)
    _insert(connection, "provider.enabled.utaitedb", text and portraits)
    if text != portraits:
        _insert(connection, REVIEW, True)
    connection.execute(
        sa.text("DELETE FROM metadata_settings WHERE key=:key"), {"key": LEGACY_ARTWORK}
    )
    connection.execute(
        sa.text(
            "DELETE FROM server_settings WHERE key IN ('neteaseLyrics','utaiteMetadata')"
        )
    )


def downgrade():
    connection = op.get_bind()
    state = {
        name: _read_json(
            connection, "metadata_settings", "value", "provider.enabled." + name
        )
        is True
        for name in ("deezer", "utaitedb", "netease")
    }
    connection.execute(
        sa.text(
            "INSERT OR REPLACE INTO metadata_settings(key,value,updated_at) "
            "VALUES(:key,:value,CURRENT_TIMESTAMP)"
        ),
        {
            "key": LEGACY_ARTWORK,
            "value": json.dumps({name: state[name] for name in ("deezer", "utaitedb")}),
        },
    )
    connection.execute(
        sa.text(
            "INSERT OR REPLACE INTO server_settings(key,value_json) VALUES(:key,:value)"
        ),
        [
            {"key": "neteaseLyrics", "value": json.dumps(state["netease"])},
            {"key": "utaiteMetadata", "value": json.dumps(state["utaitedb"])},
        ],
    )
    connection.execute(
        sa.text(
            "DELETE FROM metadata_settings WHERE key IN "
            "('provider.enabled.deezer','provider.enabled.utaitedb',"
            "'provider.enabled.netease','provider.review.utaitedb')"
        )
    )
