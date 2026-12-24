"""Typed server preferences. Secrets, media mounts and device settings never enter this store."""

import json
import math
import os
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

_updates = Lock()
ENV = {
    "playbackIdleSeconds": "PLAYBACK_SESSION_IDLE_TIMEOUT_SECONDS",
    "publicWebUrl": "ZENSTREAM_PUBLIC_WEB_URL",
    "corsOrigins": "CORS_ORIGINS",
    "neteaseLyrics": "ZENSTREAM_NETEASE_LYRICS",
    "utaiteMetadata": "ZENSTREAM_UTAITE_METADATA",
    "metadataProviderTimeout": "METADATA_PROVIDER_TIMEOUT_SECONDS",
    "metadataImageTimeout": "METADATA_IMAGE_TIMEOUT_SECONDS",
}
DEFAULTS = {
    "playbackIdleSeconds": 45.0,
    "publicWebUrl": "",
    "corsOrigins": [],
    "neteaseLyrics": False,
    "utaiteMetadata": False,
    "metadataProviderTimeout": 20.0,
    "metadataImageTimeout": 20.0,
}
NETWORK = {"publicWebUrl", "corsOrigins"}
METADATA_TIMEOUTS = {"metadataProviderTimeout", "metadataImageTimeout"}
RESTART_SETTINGS = NETWORK | METADATA_TIMEOUTS
_active = {}


class SettingsChange(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: int = Field(ge=0)
    settings: dict[
        Literal[
            "playbackIdleSeconds",
            "publicWebUrl",
            "corsOrigins",
            "neteaseLyrics",
            "utaiteMetadata",
            "metadataProviderTimeout",
            "metadataImageTimeout",
        ],
        bool | str | list[str] | float,
    ] = Field(min_length=1, max_length=len(ENV))


class Conflict(Exception):
    pass


def _url(value, origin=False):
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.port == 0
        or any(c in value for c in "\\?#*%")
        or any(ord(c) < 33 or c.isspace() for c in value)
        or (origin and parsed.path not in ("", "/"))
    ):
        raise ValueError
    return value.rstrip("/")


def validate(key, value):
    if (
        key == "playbackIdleSeconds"
        and type(value) in (int, float)
        and 15 <= value <= 3600
    ):
        return float(value)
    if key == "publicWebUrl":
        return "" if value == "" else _url(value)
    if key == "corsOrigins" and isinstance(value, list) and len(value) <= 100:
        return list(dict.fromkeys(_url(item, True) for item in value))
    if key in ("neteaseLyrics", "utaiteMetadata") and type(value) is bool:
        return value
    if key in METADATA_TIMEOUTS and type(value) in (int, float) and 3 <= value <= 60:
        return float(value)
    raise ValueError


def override(key):
    raw = os.getenv(ENV[key])
    if raw is None:
        return None
    raw = raw.strip()
    if key in METADATA_TIMEOUTS:
        if not raw:
            return None
        try:
            value = float(raw)
            if math.isfinite(value):
                return value
        except ValueError:
            pass
        return DEFAULTS[key]
    if key == "playbackIdleSeconds":
        try:
            return max(15.0, min(float(raw), 3600.0))
        except ValueError:
            return DEFAULTS[key]
    if key == "neteaseLyrics":
        return raw.lower() in {"1", "true", "yes", "on"}
    if key == "utaiteMetadata":
        return raw == "1"
    if key == "corsOrigins":
        return [item.strip() for item in raw.split(",") if item.strip()]
    return raw.rstrip("/")


def current(key, *, default=None):
    value = override(key)
    fallback = DEFAULTS[key] if default is None else default
    return _active.get(key, fallback) if value is None else value


def _read(cursor):
    return {
        key: validate(key, json.loads(value))
        for key, value in cursor.execute("SELECT key,value_json FROM server_settings")
        if key in ENV
    }


def initialize(db):
    global _active
    with db.transaction() as cursor:
        row = cursor.execute(
            "SELECT imported_at FROM server_installation WHERE id=1"
        ).fetchone()
        if not row:
            raise RuntimeError("Missing server installation record")
        if row[0] is None:
            imported_keys = ENV
        else:
            imported_keys = METADATA_TIMEOUTS
        for key in imported_keys:
            value = override(key)
            if value is not None:
                try:
                    value = validate(key, value)
                except ValueError:
                    # Legacy deployments may supply formats outside the editor's schema.
                    # Keep honoring the live override without copying it into SQLite.
                    continue
                cursor.execute(
                    "INSERT OR IGNORE INTO server_settings VALUES (?,?)",
                    (key, json.dumps(value)),
                )
        if row[0] is None:
            cursor.execute(
                "UPDATE server_installation SET imported_at=CURRENT_TIMESTAMP WHERE id=1"
            )
        values = _read(cursor)
    _active = values


def _response(revision, values):
    settings = {}
    for key, default in DEFAULTS.items():
        forced = override(key)
        value = forced if forced is not None else values.get(key, default)
        settings[key] = {
            "value": value,
            "source": "environment"
            if forced is not None
            else "database"
            if key in values
            else "default",
            "editable": forced is None,
            "restartRequired": key in RESTART_SETTINGS and value != current(key),
        }
    return {"revision": revision, "settings": settings}


def settings(db, change=None, actor=None, *, preview=False):
    with _updates:
        return _settings(db, change, actor, preview)


def _settings(db, change, actor, preview):
    global _active
    with db.transaction() as cursor:
        revision = cursor.execute(
            "SELECT revision FROM server_installation WHERE id=1"
        ).fetchone()[0]
        values = _read(cursor)
        if change is not None:
            if change.revision != revision:
                raise Conflict("Settings changed. Reload before saving.")
            for key, value in change.settings.items():
                if key not in ENV or override(key) is not None:
                    raise ValueError
                values[key] = validate(key, value)
            if not preview:
                cursor.executemany(
                    "INSERT INTO server_settings(key,value_json) VALUES (?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    [(key, json.dumps(values[key])) for key in change.settings],
                )
                revision += 1
                cursor.execute(
                    "UPDATE server_installation SET revision=?,updated_at=CURRENT_TIMESTAMP,updated_by=? WHERE id=1",
                    (revision, actor),
                )
    if change is not None and not preview:
        _active = {
            **_active,
            **{key: value for key, value in values.items() if key not in RESTART_SETTINGS},
        }
    return _response(revision, values)
