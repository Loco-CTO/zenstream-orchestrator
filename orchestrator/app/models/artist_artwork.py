"""Persist administrator opt-ins for provider artist artwork."""

import json
import sqlite3

from app.config import Config
from app.models.metadata import iso_now

_KEY = "artist_artwork_provider_settings"
_PROVIDERS = ("deezer", "utaitedb")


def _read_settings(row):
    try:
        values = json.loads(row[0]) if row else None
    except (TypeError, ValueError):
        values = None
    return {
        provider: isinstance(values, dict) and values.get(provider) is True
        for provider in _PROVIDERS
    }


class ArtistArtworkSettings:
    def __init__(self, db=None):
        self.db = db if db is not None else Config().database

    def get(self):
        try:
            rows = self.db.read_execute(
                "SELECT value FROM metadata_settings WHERE key=?", (_KEY,)
            )
        except sqlite3.Error:
            return _read_settings(None)
        return _read_settings(rows[0] if rows else None)

    def update(self, changes):
        if (
            not isinstance(changes, dict)
            or not changes
            or any(
                key not in _PROVIDERS or type(value) is not bool
                for key, value in changes.items()
            )
        ):
            raise ValueError("Set at least one of deezer or utaitedb to true or false.")
        # Read and merge on the writer cursor under BEGIN IMMEDIATE, so
        # concurrent edits of different providers cannot race or overwrite.
        with self.db.transaction() as cursor:
            cursor.execute("SELECT value FROM metadata_settings WHERE key=?", (_KEY,))
            values = _read_settings(cursor.fetchone())
            values.update(changes)
            cursor.execute(
                "INSERT INTO metadata_settings(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (_KEY, json.dumps(values), iso_now()),
            )
        return values
