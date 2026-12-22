"""Trusted, bundled metadata adapters. No executable code comes from settings."""

from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from types import MappingProxyType


@dataclass(frozen=True)
class Plugin:
    id: str
    name: str
    factory: Callable
    types: tuple[str, ...] = ("api_key",)
    pin: bool = False
    storage_key: str = "apiKey"
    legacy_readback: bool = False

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
        return {
            "id": self.id,
            "name": self.name,
            "credentialTypes": list(self.types),
            "supportsPin": self.pin,
            **status,
        }


def tmdb(key, kind):
    from app.providers import TMDBClient

    return TMDBClient(key, kind)


def tvdb(key, kind):
    from app.providers import TVDBClient

    return TVDBClient(key)


def lastfm(key, kind):
    from app.providers import LastFmClient

    return LastFmClient(key)


def musicbrainz(key, kind):
    from app.providers import MusicBrainzClient

    return MusicBrainzClient()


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
                legacy_readback=True,
            ),
            Plugin("tvdb", "TheTVDB", tvdb, pin=True, legacy_readback=True),
            Plugin("lastfm", "Last.fm", lastfm),
            Plugin("musicbrainz", "MusicBrainz and Cover Art Archive", musicbrainz, ()),
        )
    }
)

# Existing service instances invalidate their cached client on the next lookup.
_sequence = count(1)
generations = {key: 0 for key in PLUGINS}


def invalidate(provider):
    generations[provider] = next(_sequence)
