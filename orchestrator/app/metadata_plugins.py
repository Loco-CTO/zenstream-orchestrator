"""Trusted, bundled metadata adapters. No executable code comes from settings."""

from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from types import MappingProxyType


@dataclass(frozen=True)
class Plugin:
    id: str
    name: str
    factory: Callable | None
    types: tuple[str, ...] = ("api_key",)
    pin: bool = False
    storage_key: str = "apiKey"
    capabilities: tuple[str, ...] = ()
    primary: bool = True
    toggle: bool = True
    artist_enrichment: bool = False
    default_enabled: bool = True

    def parse(self, data):
        if not self.types:
            raise ValueError("This provider uses no key.")
        kind = (
            data.get("credentialType") or "api_key"
            if len(self.types) > 1
            else "api_key"
        )
        # Legacy clients use either spelling. TMDB prefers credential.
        fields = (
            ("credential", "apiKey")
            if self.storage_key == "value"
            else ("apiKey", "credential")
        )
        value = data.get(fields[0]) or data.get(fields[1])
        if not isinstance(value, str) or not value.strip() or kind not in self.types:
            raise ValueError("Invalid credential or credential type.")
        credential = {self.storage_key: value.strip()}
        if self.pin:
            credential["pin"] = str(data.get("pin") or "").strip()
        return credential, kind

    def describe(self, status):
        enabled = permitted(self.id)
        state = (
            "disabled"
            if not enabled
            else "missing_credentials"
            if not status["configured"]
            else "local"
            if self.id == "local"
            else _health.get(self.id, "untested")
        )
        return {
            "health": state,
            "id": self.id,
            "name": self.name,
            "credentialTypes": list(self.types),
            "supportsPin": self.pin,
            "capabilities": list(self.capabilities),
            "enabled": enabled,
            "toggle": self.toggle,
            "requiresEnablementReview": self.id == "utaitedb" and _partial_utaite(),
            **status,
        }


def tmdb(key, kind):
    from app.providers import TMDBClient

    return TMDBClient(key, kind)


def tvdb(key, kind):
    from app.providers import TVDBClient

    return TVDBClient(key)


def musicbrainz(key, kind):
    from app.providers import MusicBrainzClient

    return MusicBrainzClient()


def permitted(provider, db=None):
    if provider == "local":
        return True
    plugin = PLUGINS.get(provider)
    if plugin is None:
        return False
    from app.config import Config

    rows = (db if db is not None else Config().database).read_execute(
        "SELECT value FROM metadata_settings WHERE key=?",
        ("provider.enabled." + provider,),
    )
    return rows[0][0] == "true" if rows else plugin.default_enabled


def _partial_utaite():
    from app.config import Config

    return bool(
        Config().database.read_execute(
            "SELECT 1 FROM metadata_settings WHERE key='provider.review.utaitedb' AND value='true'"
        )
    )


def set_enabled(provider, enabled, db=None):
    from app.config import Config
    from app.models.metadata import iso_now

    if not PLUGINS[provider].toggle or type(enabled) is not bool:
        raise ValueError
    with (db if db is not None else Config().database).transaction() as cursor:
        cursor.execute(
            "INSERT INTO metadata_settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            ("provider.enabled." + provider, "true" if enabled else "false", iso_now()),
        )
        if provider == "utaitedb" and enabled:
            cursor.execute(
                "DELETE FROM metadata_settings WHERE key='provider.review.utaitedb'"
            )
    invalidate(provider)


def needs_links():
    return any(permitted(p.id) for p in PLUGINS.values() if p.artist_enrichment)


def utaite(payload, mbid, result):
    from app import utaite_artwork, utaite_metadata

    identity = utaite_metadata.linked_artist_id(payload, mbid)
    if not identity:
        return
    result[utaite_artwork.RELATION_ID_FIELD] = identity
    if info := utaite_metadata.artist_lookup.get(identity):
        # Retain the historical namespace consumed by projections and old clients.
        result.setdefault("providers", {}).setdefault("musicbrainz", {})["utaitedb"] = (
            info
        )


def deezer(payload, mbid, result):
    from app import deezer_artwork

    identity = deezer_artwork.linked_artist_id(payload, mbid)
    if identity:
        result[deezer_artwork.RELATION_ID_FIELD] = identity


def enrich_artist(payload, mbid, result):
    import logging

    for plugin in PLUGINS.values():
        if not plugin.artist_enrichment:
            continue
        key = plugin.id
        try:
            if permitted(key):
                plugin.factory(payload, mbid, result)
        except Exception as exc:  # noqa: BLE001 - isolate optional adapters from primary results
            logging.getLogger(__name__).warning(
                "Optional artist provider %s unavailable (%s)", key, type(exc).__name__
            )


PLUGINS = MappingProxyType(
    {
        p.id: p
        for p in (
            Plugin(
                "tmdb",
                "TMDB",
                tmdb,
                ("api_key", "read_access_token", "bearer", "v4"),
                storage_key="value",
                capabilities=("Movies", "Series", "Episodes", "Artwork"),
            ),
            Plugin(
                "tvdb",
                "TheTVDB",
                tvdb,
                pin=True,
                capabilities=("Series", "Episodes", "Movies", "Artwork"),
            ),
            Plugin(
                "musicbrainz",
                "MusicBrainz",
                musicbrainz,
                (),
                capabilities=("Artists", "Releases", "Recordings", "Relationships"),
            ),
            Plugin(
                "coverartarchive",
                "Cover Art Archive",
                None,
                (),
                capabilities=("Release artwork via MusicBrainz",),
                primary=False,
            ),
            Plugin(
                "utaitedb",
                "UtaiteDB",
                utaite,
                (),
                artist_enrichment=True,
                capabilities=(
                    "Linked artist names and profile links",
                    "Artist portraits",
                ),
                primary=False,
                default_enabled=False,
            ),
            Plugin(
                "deezer",
                "Deezer",
                deezer,
                (),
                artist_enrichment=True,
                capabilities=("Linked artist portraits",),
                primary=False,
                default_enabled=False,
            ),
            Plugin(
                "netease",
                "NetEase",
                None,
                (),
                capabilities=("Missing lyrics on request",),
                primary=False,
                default_enabled=False,
            ),
            Plugin(
                "local",
                "Local files",
                None,
                (),
                capabilities=("Embedded tags", "Sidecars", "Artwork", "Lyrics"),
                primary=False,
                toggle=False,
            ),
        )
    }
)

# Existing service instances invalidate their cached client on the next lookup.
_sequence = count(1)
generations = {key: 0 for key in PLUGINS}


# Keep only categorical observations. Never retain requests, exceptions or credentials.
_health: dict[str, str] = {}


def observe(provider, status):
    if provider in PLUGINS:
        _health[provider] = (
            "ok"
            if status == 200
            else "credential_rejected"
            if status in (401, 403)
            else "rate_limited"
            if status == 429
            else "unavailable"
        )


def invalidate(provider):
    _health.pop(provider, None)
    generations[provider] = next(_sequence)
