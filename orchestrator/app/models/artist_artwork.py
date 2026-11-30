"""Persist administrator opt-ins for provider artist artwork."""

import json
import sqlite3

from app.config import Config
from app.models.metadata import iso_now

_KEY = "artist_artwork_provider_settings"
_PROVIDERS = ("deezer", "utaitedb")


class ArtistArtworkSettings:
    def __init__(self, db=None):
        self.db = db if db is not None else Config().database

    def get(self):
        settings = dict.fromkeys(_PROVIDERS, False)
        try:
            rows = self.db.read_execute(
                "SELECT value FROM metadata_settings WHERE key=?", (_KEY,)
            )
            values = json.loads(rows[0][0]) if rows else None
        except (sqlite3.Error, ValueError, TypeError):
            return settings
        if isinstance(values, dict):
            return {provider: values.get(provider) is True for provider in _PROVIDERS}
        return settings

    def update(self, values):
        if (
            not isinstance(values, dict)
            or set(values) != set(_PROVIDERS)
            or any(type(value) is not bool for value in values.values())
        ):
            raise ValueError("Deezer and UtaiteDB settings must be booleans.")
        with self.db.transaction() as cursor:
            cursor.execute(
                "INSERT INTO metadata_settings(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (_KEY, json.dumps(values), iso_now()),
            )
        return values
