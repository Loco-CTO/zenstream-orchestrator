from __future__ import annotations

import copy
import random
import re
import ssl
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import pycountry
from app.language_registry import language_options as registry_language_options
from app.language_registry import normalize_language
from app.logging_config import get_logger
from app.metadata_domain import (
    ARTWORK_CATEGORIES,
    choose_artwork,
    is_language_code_placeholder,
)
from app.metadata_plugins import (
    PLUGINS,
    enrich_artist,
    generations,
    needs_links,
    observe,
    permitted,
)
from app.models.metadata import MetadataCache, MetadataCredentials
from version import __version__


class ProviderError(RuntimeError):
    pass


class ProviderNotFoundError(ProviderError):
    pass


logger = get_logger("providers")


_MUSICBRAINZ_RELATIONSHIP_ID_PATTERNS = {
    "imdb.com": ("imdb", re.compile(r"/title/(tt[0-9]+)(?:/|$)", re.IGNORECASE)),
    "themoviedb.org": (
        "tmdb",
        re.compile(r"/(?:movie|tv)/([0-9]+)(?:[-/]|$)", re.IGNORECASE),
    ),
    "thetvdb.com": (
        "tvdb",
        re.compile(r"/(?:series|movies)/(?:[^/]+/)?([0-9]+)(?:[-/]|$)", re.IGNORECASE),
    ),
}


PRIMARY = "Primary"
BACKDROP = "Backdrop"
LOGO = "Logo"
BANNER = "Banner"
IMAGE_TYPES = set(ARTWORK_CATEGORIES)

PRIMARY_PROVIDER_BY_ENTITY = {
    "series": "tvdb",
    "season": "tvdb",
    "episode": "tvdb",
    "movie": "tmdb",
    "artist": "musicbrainz",
    "release": "musicbrainz",
    "release_group": "musicbrainz",
    "track": "musicbrainz",
    "recording": "musicbrainz",
    "collection": "tvdb",
}


def _image(
    image_type: str,
    url: str,
    *,
    language: str | None = None,
    provider: str,
    source_type: str | None = None,
    score: float = 0,
    width: int = 0,
    height: int = 0,
    provider_language: str | None = None,
) -> dict:
    value = {
        "type": image_type,
        "language": language,
        "url": url,
        "score": score or 0,
        "width": width or 0,
        "height": height or 0,
        "provider": provider,
    }
    if provider_language and provider_language.lower() != (language or "").lower():
        value["providerLanguage"] = provider_language
    if source_type is not None:
        value["sourceType"] = source_type
    return value


def _trailer_url(
    site: str | None, key: str | None, value: dict | None = None
) -> str | None:
    value = value or {}
    direct = (
        value.get("url")
        or value.get("link")
        or value.get("videoUrl")
        or value.get("youtubeUrl")
    )
    if isinstance(direct, str) and direct.startswith(("http://", "https://")):
        return direct
    if not key:
        return None
    site = (site or "").strip().lower()
    if site == "youtube":
        return f"https://www.youtube.com/watch?v={key}"
    if site == "vimeo":
        return f"https://vimeo.com/{key}"
    return None


def _normalize_trailers(values: object, provider: str) -> list[dict]:
    """Normalize TMDB/TVDB trailer records to one URL-bearing shape."""
    if isinstance(values, dict):
        values = values.get("results") or values.get("data") or []
    result = []
    seen_records = set()
    for trailer in values if isinstance(values, list) else []:
        if isinstance(trailer, str):
            trailer = {"url": trailer}
        if not isinstance(trailer, dict):
            continue
        site = trailer.get("site") or trailer.get("provider") or trailer.get("source")
        key = trailer.get("key") or trailer.get("videoId")
        url = _trailer_url(site, str(key) if key is not None else None, trailer)
        if not url:
            continue
        language_tag = _trailer_language_tag(trailer)
        identity = (url, language_tag)
        if identity in seen_records:
            continue
        seen_records.add(identity)
        result.append(
            {
                "url": url,
                "site": site,
                "key": str(key) if key is not None else None,
                "name": trailer.get("name") or trailer.get("title"),
                "type": trailer.get("type") or "Trailer",
                "official": trailer.get("official"),
                "language": language_tag,
                "provider": provider,
            }
        )
    return result


def _trailer_language_tag(trailer: dict) -> str | None:
    """Return a canonical language/region tag for a provider video record."""
    explicit = (
        trailer.get("language")
        or trailer.get("languageCode")
        or trailer.get("iso_639_1")
    )
    if not explicit:
        return None
    tag = _normalize_language_tag(str(explicit))
    country = str(trailer.get("iso_3166_1") or trailer.get("country") or "").strip()
    if "-" not in tag and country:
        tag = f"{tag}-{country.upper()}"
    return tag or None


def _name(value: Any) -> str | None:
    if isinstance(value, dict):
        return value.get("name") or value.get("title") or value.get("value")
    return str(value) if value else None


def _names(values: Any) -> list[str]:
    return [value for value in (_name(item) for item in values or []) if value]


def _normalize_language_tag(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return normalize_language(raw, allow_unsupported=True)
    except ValueError:
        parts = raw.replace("_", "-").split("-", 1)
        return (
            parts[0].lower()
            if len(parts) == 1
            else f"{parts[0].lower()}-{parts[1].upper()}"
        )


def _catalog_language_tag(
    provider_code: str, name: str | None = None, short_code: str | None = None
) -> str:
    """Resolve a provider language record through ISO catalogs without language-pair tables."""
    raw = str(provider_code or "").strip().lower()
    canonical = _normalize_language_tag(short_code)
    language_name, _, qualifier = str(name or "").partition(" - ")
    if not canonical:
        language = None
        for lookup in (
            {"alpha_2": raw} if len(raw) == 2 else {},
            {"alpha_3": raw} if len(raw) == 3 else {},
            {"bibliographic": raw} if len(raw) == 3 else {},
        ):
            if not lookup:
                continue
            language = pycountry.languages.get(**lookup)
            if language:
                break
        if not language and language_name:
            try:
                language = pycountry.languages.lookup(language_name)
            except LookupError:
                language = None
        canonical = str(getattr(language, "alpha_2", "") or raw).lower()
    if qualifier and canonical:
        try:
            country = pycountry.countries.lookup(qualifier)
        except LookupError:
            country = None
        if country:
            canonical = f"{_language_family(canonical)}-{country.alpha_2.upper()}"
    return canonical or raw


class ProviderLanguageCatalog:
    """Bidirectional provider-code and canonical-locale resolver."""

    def __init__(self):
        self.provider_to_canonical: dict[str, str] = {}
        self.provider_spelling: dict[str, str] = {}
        self.canonical_to_provider: dict[str, str] = {}

    def register(
        self, provider_code: str, canonical: str, *, prefer: bool = False
    ) -> None:
        provider = str(provider_code or "").strip()
        canonical_tag = _normalize_language_tag(canonical)
        if not provider or not canonical_tag:
            return
        provider_key = provider.lower()
        self.provider_to_canonical[provider_key] = canonical_tag
        self.provider_spelling[provider_key] = provider
        if prefer or canonical_tag not in self.canonical_to_provider:
            self.canonical_to_provider[canonical_tag] = provider
        base = _language_family(canonical_tag)
        if "-" not in canonical_tag and (
            prefer or base not in self.canonical_to_provider
        ):
            self.canonical_to_provider[base] = provider

    def canonical(self, provider_code: str | None) -> str | None:
        if not provider_code:
            return None
        raw = str(provider_code).strip()
        return self.provider_to_canonical.get(raw.lower(), _normalize_language_tag(raw))

    def provider(self, locale: str | None) -> str:
        raw = str(locale or "").strip()
        normalized = _normalize_language_tag(raw)
        provider_key = raw.lower()
        provider_canonical = self.provider_to_canonical.get(provider_key)
        # A provider code that means a more specific canonical locale (for
        # example a regional provider code) must remain directly addressable.
        if provider_canonical and provider_canonical != normalized:
            return self.provider_spelling[provider_key]
        return self.canonical_to_provider.get(
            normalized,
            self.canonical_to_provider.get(_language_family(normalized), raw),
        )


class ProviderClient:
    def __init__(self, timeout: float = 20):
        from app.server_settings import current

        configured = current("metadataProviderTimeout", default=timeout)
        self.timeout = max(3.0, min(60.0, configured))
        self._http_clients = {}
        self._http_clients_lock = threading.Lock()
        self._diagnostic_lock = threading.Lock()
        self._request_count = 0
        self._request_elapsed_seconds = 0.0

    def diagnostics(self) -> dict[str, float | int]:
        with self._diagnostic_lock:
            return {
                "requests": self._request_count,
                "elapsed_seconds": self._request_elapsed_seconds,
            }

    def _http_client(self, verify=True):
        key = (id(verify), self.timeout)
        with self._http_clients_lock:
            client = self._http_clients.get(key)
            if client is None:
                client = httpx.Client(
                    timeout=self.timeout,
                    verify=verify,
                    limits=httpx.Limits(
                        max_connections=32, max_keepalive_connections=16
                    ),
                )
                self._http_clients[key] = client
            return client

    def _request_response(self, url: str, **kwargs) -> httpx.Response:
        started = time.monotonic()
        client_name = type(self).__name__
        request_provider = (
            "coverartarchive"
            if url.startswith("https://coverartarchive.org/")
            else getattr(self, "plugin_id", None)
        )
        request_params = dict(kwargs.get("params") or {})
        request_params.pop("api_key", None)
        logger.info(
            "metadata provider request start client=%s url=%s timeout_seconds=%.1f params=%s",
            client_name,
            url,
            self.timeout,
            request_params,
        )
        try:
            logger.debug("provider request url=%s params=%s", url, request_params)
            verify = kwargs.pop("verify", True)
            follow_redirects = kwargs.pop("follow_redirects", False)
            retry_wait = kwargs.pop("retry_wait", None)
            client = self._http_client(verify)
            response = None
            for attempt in range(3):
                try:
                    if getattr(self, "plugin_id", None) and (
                        not permitted(self.plugin_id)
                        or self.plugin_generation != generations[self.plugin_id]
                    ):
                        raise ProviderError("Provider disabled")
                    if request_provider == "coverartarchive" and not permitted(
                        request_provider
                    ):
                        raise ProviderError("Cover Art Archive disabled")
                    if request_provider == "coverartarchive" and follow_redirects:
                        response = self._cover_art_response(client, url, **kwargs)
                    else:
                        response = client.get(
                            url,
                            timeout=self.timeout,
                            follow_redirects=follow_redirects,
                            **kwargs,
                        )
                except httpx.TransportError as error:
                    if attempt == 2:
                        raise
                    delay = min(5.0, 0.25 * (2**attempt)) * random.uniform(0.8, 1.2)
                    logger.warning(
                        "metadata provider transport retry client=%s url=%s delay_seconds=%.2f attempt=%s error=%s",
                        client_name,
                        url,
                        delay,
                        attempt + 1,
                        type(error).__name__,
                    )
                    if retry_wait is not None:
                        retry_wait(delay)
                    else:
                        time.sleep(delay)
                    continue
                if response.status_code not in {429, 502, 503, 504} or attempt == 2:
                    break
                retry_after = response.headers.get("retry-after")
                try:
                    delay = (
                        float(retry_after)
                        if retry_after is not None
                        else 0.25 * (2**attempt) * random.uniform(0.8, 1.2)
                    )
                except ValueError:
                    delay = 0.25 * (2**attempt) * random.uniform(0.8, 1.2)
                delay = max(0.05, min(5.0, delay))
                logger.warning(
                    "metadata provider request retry client=%s url=%s status=%s delay_seconds=%.2f attempt=%s",
                    client_name,
                    url,
                    response.status_code,
                    delay,
                    attempt + 1,
                )
                if retry_wait is not None:
                    retry_wait(delay)
                else:
                    time.sleep(delay)
            assert response is not None
            if response.status_code == 404:
                logger.info(
                    "metadata provider resource not found client=%s url=%s duration_seconds=%.1f",
                    client_name,
                    url,
                    time.monotonic() - started,
                )
                raise ProviderNotFoundError("provider resource not found")
            response.raise_for_status()
            observe(request_provider, 200)
            logger.info(
                "metadata provider request complete client=%s url=%s status=%s duration_seconds=%.1f",
                client_name,
                url,
                response.status_code,
                time.monotonic() - started,
            )
            return response
        except (httpx.HTTPError, ValueError) as error:
            observe(
                request_provider,
                getattr(getattr(error, "response", None), "status_code", 0),
            )
            logger.warning(
                "metadata provider request failed client=%s url=%s duration_seconds=%.1f error=%s",
                client_name,
                url,
                time.monotonic() - started,
                type(error).__name__,
            )
            raise ProviderError(
                f"provider request failed: {type(error).__name__}"
            ) from None
        finally:
            with self._diagnostic_lock:
                self._request_count += 1
                self._request_elapsed_seconds += max(0.0, time.monotonic() - started)

    def _cover_art_response(self, client, url, **kwargs):
        # The archive redirects to its storage hosts. Check policy at each
        # request so turning the provider off stops requests after a redirect.
        for _ in range(6):
            if not permitted("coverartarchive") or not permitted("musicbrainz"):
                raise ProviderError("Cover Art Archive lookup disabled")
            response = client.get(
                url, timeout=self.timeout, follow_redirects=False, **kwargs
            )
            if not response.is_redirect or response.next_request is None:
                return response
            target = response.next_request.url
            host = target.host
            if (
                target.scheme != "https"
                or target.userinfo
                or target.port not in (None, 443)
                or not (
                    host in {"coverartarchive.org", "archive.org"}
                    or host.endswith(".archive.org")
                )
            ):
                raise ProviderError("Unsupported Cover Art Archive redirect")
            url = str(target)
        raise ProviderError("Cover Art Archive redirect limit exceeded")

    def _get(self, url: str, **kwargs) -> dict:
        response = self._request_response(url, **kwargs)
        try:
            payload = response.json()
        except ValueError as error:
            logger.warning(
                "metadata provider response was not JSON client=%s url=%s error=%s",
                type(self).__name__,
                url,
                type(error).__name__,
            )
            raise ProviderError(
                f"provider request failed: {type(error).__name__}"
            ) from None
        logger.debug(
            "provider response url=%s status=%s payload=%s",
            url,
            response.status_code,
            payload,
        )
        return payload

    def _get_text(self, url: str, **kwargs) -> str:
        response = self._request_response(url, **kwargs)
        payload = response.text
        logger.debug(
            "provider text response url=%s status=%s length=%s",
            url,
            response.status_code,
            len(payload),
        )
        return payload


class TMDBClient(ProviderClient):
    base_url = "https://api.themoviedb.org/3"
    _language_catalog = ProviderLanguageCatalog()
    _language_codes_loaded = False
    _language_codes_lock = threading.Lock()

    def __init__(
        self, credentials: dict, credential_type: str = "api_key", timeout: float = 20
    ):
        super().__init__(timeout)
        self.credentials = credentials
        self.credential_type = credential_type

    def _request(self, path: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        headers = {"Accept": "application/json"}
        value = self.credentials.get("value") or self.credentials.get("apiKey")
        if not value:
            raise ProviderError("TMDB credential is empty")
        if self.credential_type in {"read_access_token", "bearer", "v4"}:
            headers["Authorization"] = f"Bearer {value}"
        else:
            params["api_key"] = value
        return self._get(f"{self.base_url}{path}", params=params, headers=headers)

    def _language_code(self, locale: str) -> str:
        with self._language_codes_lock:
            if not self._language_codes_loaded:
                try:
                    values = self._request("/configuration/languages")
                    for value in values if isinstance(values, list) else []:
                        if not isinstance(value, dict):
                            continue
                        code = str(value.get("iso_639_1") or "").lower()
                        if code:
                            self.__class__._language_catalog.register(code, code)
                    primary_translations = self._request(
                        "/configuration/primary_translations"
                    )
                    for value in (
                        primary_translations
                        if isinstance(primary_translations, list)
                        else []
                    ):
                        code = str(value or "").strip()
                        if "-" in code:
                            canonical = _normalize_language_tag(code)
                            self.__class__._language_catalog.register(
                                code, canonical, prefer=True
                            )
                            self.__class__._language_catalog.canonical_to_provider[
                                _language_family(canonical)
                            ] = code
                except ProviderError:
                    logger.warning(
                        "TMDB language catalog unavailable; using locale fallback"
                    )
                self.__class__._language_codes_loaded = True
        return self._language_catalog.provider(_normalize_language_tag(locale))

    def _canonical_language(self, value: str | None) -> tuple[str | None, str | None]:
        if not value:
            return None, None
        raw = value.strip()
        return self._language_catalog.canonical(raw), raw

    @staticmethod
    def _include_image_language(language: str) -> str:
        """Keep localized and language-neutral TMDB artwork in appended images.

        TMDB applies the ``language`` filter to the appended ``images``
        response too.  Without this parameter, an English details request can
        return no posters even when the title has artwork; TMDB documents
        ``include_image_language`` as the fallback for this case.
        """
        values = [language, _language_family(language), "null"]
        return ",".join(dict.fromkeys(value for value in values if value))

    def test(self) -> None:
        self._request("/configuration")

    def search(
        self, entity_type: str, query: str, year: str | None = None
    ) -> list[dict]:
        kind = "tv" if entity_type in {"series", "episode"} else "movie"
        params = {"query": query, "language": "en"}
        if year and year.isdigit():
            params["year" if kind == "movie" else "first_air_date_year"] = year
        payload = self._request(f"/search/{kind}", params=params)
        return [
            {
                "provider": "tmdb",
                "providerId": str(value.get("id")),
                "title": value.get("title") or value.get("name"),
                "year": (
                    value.get("release_date") or value.get("first_air_date") or ""
                )[:4]
                or None,
                "overview": value.get("overview"),
            }
            for value in payload.get("results", [])
            if value.get("id")
        ]

    def details(self, entity_type: str, provider_id: str, locale: str) -> dict:
        return self.details_all_locales(entity_type, provider_id, [locale])[locale]

    def collection_details(self, provider_id: str, locale: str) -> dict:
        """Fetch collection membership without the heavier metadata joins."""
        return self._request(
            f"/collection/{quote(provider_id)}",
            params={"language": self._language_code(locale)},
        )

    @staticmethod
    def _translation_for(payload: dict, locale: str) -> dict:
        normalized = _normalize_language_tag(locale)
        language, _, region = normalized.partition("-")
        candidates = []
        for translation in (payload.get("translations") or {}).get(
            "translations", []
        ) or []:
            if not isinstance(translation, dict):
                continue
            if str(translation.get("iso_639_1") or "").lower() != language:
                continue
            country = str(translation.get("iso_3166_1") or "").upper()
            rank = 0 if region and country == region else 1 if not region else 2
            candidates.append((rank, translation.get("data") or {}))
        return min(candidates, default=(99, {}), key=lambda value: value[0])[1]

    def details_all_locales(
        self, entity_type: str, provider_id: str, locales: list[str]
    ) -> dict[str, dict]:
        if not locales:
            return {}
        languages = [self._language_code(locale) for locale in locales]
        language = languages[0]
        image_language = ",".join(
            dict.fromkeys(
                value
                for current in languages
                for value in self._include_image_language(current).split(",")
            )
        )
        video_language = ",".join(
            dict.fromkeys(_language_family(current) for current in languages)
        )
        if entity_type == "season":
            series_id, season = provider_id.split(":", 1)
            try:
                payload = self._request(
                    f"/tv/{quote(series_id)}/season/{quote(season)}",
                    params={
                        "language": language,
                        "include_image_language": image_language,
                        "include_video_language": video_language,
                        "append_to_response": "images,external_ids,videos,translations",
                    },
                )
            except ProviderNotFoundError:
                logger.info(
                    "TMDB season layout has no matching resource provider_id=%s",
                    provider_id,
                )
                payload = {}
        elif entity_type == "episode":
            series_id, season, episode = provider_id.split(":", 2)
            try:
                payload = self._request(
                    f"/tv/{quote(series_id)}/season/{quote(season)}/episode/{quote(episode)}",
                    params={
                        "language": language,
                        "include_image_language": image_language,
                        "include_video_language": video_language,
                        "append_to_response": "images,external_ids,videos,translations",
                    },
                )
            except ProviderNotFoundError:
                logger.info(
                    "TMDB episode layout has no matching resource provider_id=%s",
                    provider_id,
                )
                payload = {}
        elif entity_type == "collection":
            payload = self._request(
                f"/collection/{quote(provider_id)}", params={"language": language}
            )
            # Collection details do not support append_to_response for the
            # localized documents and artwork needed by the metadata cache.
            # Fetch these documented collection resources explicitly and join
            # them to the localized details payload below.
            payload = copy.deepcopy(payload)
            payload["translations"] = self._request(
                f"/collection/{quote(provider_id)}/translations"
            )
            payload["images"] = self._request(
                f"/collection/{quote(provider_id)}/images",
                params={
                    "language": language,
                    "include_image_language": image_language,
                },
            )
        else:
            kind = "tv" if entity_type == "series" else "movie"
            payload = self._request(
                f"/{kind}/{quote(provider_id)}",
                params={
                    "language": language,
                    "include_image_language": image_language,
                    **(
                        {"include_video_language": video_language}
                        if kind == "tv"
                        else {}
                    ),
                    "append_to_response": "images,external_ids,credits,videos,translations",
                },
            )
            if kind == "movie" and len(languages) > 1:
                primary_results = list(
                    (payload.get("videos") or {}).get("results") or []
                )
                requested_languages = []
                seen_languages = {language}
                for current in languages[1:]:
                    if current in seen_languages:
                        continue
                    seen_languages.add(current)
                    requested_languages.append(current)

                def fetch_videos(current: str) -> list[dict]:
                    try:
                        response = self._request(
                            f"/movie/{quote(provider_id)}/videos",
                            params={"language": current},
                        )
                        return list((response or {}).get("results") or [])
                    except ProviderError as error:
                        logger.warning(
                            "TMDB localized video request failed provider_id=%s language=%s error=%s",
                            provider_id,
                            current,
                            type(error).__name__,
                        )
                        return []

                localized_results = []
                with ThreadPoolExecutor(
                    max_workers=max(1, min(8, len(requested_languages)))
                ) as executor:
                    futures = [
                        executor.submit(fetch_videos, current)
                        for current in requested_languages
                    ]
                    for future in as_completed(futures):
                        localized_results.extend(future.result())
                merged_results = []
                seen_results = set()
                for record in [*primary_results, *localized_results]:
                    if not isinstance(record, dict):
                        continue
                    identity = (
                        str(
                            record.get("id")
                            or record.get("key")
                            or record.get("videoId")
                            or record.get("url")
                            or ""
                        ),
                        str(record.get("iso_639_1") or record.get("language") or ""),
                        str(record.get("iso_3166_1") or ""),
                    )
                    if identity in seen_results:
                        continue
                    seen_results.add(identity)
                    merged_results.append(record)
                payload["videos"] = {"results": merged_results}
        values = {}
        for locale in locales:
            localized = copy.deepcopy(payload)
            localized.update(self._translation_for(payload, locale))
            values[locale] = localized
        return values

    def series_hierarchy(self, provider_id: str, locale: str) -> dict:
        """Fetch season details, whose responses include their episode lists."""
        series = self.details("series", provider_id, locale)
        seasons = []
        for summary in series.get("seasons", []) or []:
            season_number = summary.get("season_number")
            if season_number is None:
                continue
            season_id = f"{provider_id}:{season_number}"
            seasons.append(
                {
                    "summary": summary,
                    "details": self.details("season", season_id, locale),
                }
            )
        return {"series": series, "seasons": seasons}

    def normalize(self, entity_type: str, provider_id: str, payload: dict) -> dict:
        title = (
            payload.get("title")
            or payload.get("name")
            or payload.get("original_title")
            or payload.get("original_name")
        )
        external = payload.get("external_ids") or {}
        ids = []
        if external.get("tvdb_id"):
            ids.append(
                {
                    "provider": "tvdb",
                    "identifierType": entity_type,
                    "id": str(external["tvdb_id"]),
                }
            )
        if external.get("imdb_id"):
            ids.append(
                {
                    "provider": "imdb",
                    "identifierType": "imdb",
                    "id": str(external["imdb_id"]),
                }
            )
        dates = (
            payload.get("release_date")
            or payload.get("first_air_date")
            or payload.get("air_date")
        )
        genres = payload.get("genres") or payload.get("tags") or []
        credits = payload.get("credits") or {}
        normalized_credits = {"cast": [], "crew": []}
        people = []
        for credit_type, source in (
            ("cast", credits.get("cast") or []),
            ("crew", credits.get("crew") or []),
        ):
            for order, person in enumerate(source):
                if not isinstance(person, dict):
                    continue
                profile = person.get("profile_path")
                entry = {
                    "id": (
                        str(person.get("id")) if person.get("id") is not None else None
                    ),
                    "name": person.get("name"),
                    "role": person.get("character")
                    or person.get("job")
                    or person.get("known_for_department"),
                    "department": person.get("known_for_department")
                    or person.get("department"),
                    "creditType": credit_type,
                    "order": person.get("order", order),
                }
                if profile:
                    entry["imageUrl"] = f"https://image.tmdb.org/t/p/w500{profile}"
                if entry["name"]:
                    normalized_credits[credit_type].append(entry)
                    people.append(entry)
        videos = _normalize_trailers(
            (payload.get("videos") or {}).get("results", []), "tmdb"
        )
        collection_ref = None
        if entity_type == "movie":
            belongs_to_collection = payload.get("belongs_to_collection")
            if isinstance(belongs_to_collection, dict):
                collection_id = belongs_to_collection.get("id")
                if collection_id is not None and str(collection_id).strip():
                    collection_ref = {
                        "id": str(collection_id),
                        "name": belongs_to_collection.get("name"),
                    }
        return {
            "title": title,
            "overview": payload.get("overview"),
            "description": payload.get("overview"),
            "date": dates or None,
            "firstAired": payload.get("first_air_date"),
            "lastAired": payload.get("last_air_date"),
            "status": payload.get("status"),
            "runtimeMinutes": payload.get("runtime")
            or ((payload.get("episode_run_time") or [None])[0]),
            "seasonNumber": payload.get("season_number"),
            "episodeNumber": payload.get("episode_number"),
            "studios": _names(payload.get("production_companies")),
            "networks": _names(payload.get("networks")),
            "productionCompanies": _names(payload.get("production_companies")),
            "originalCountry": (payload.get("origin_country") or [None])[0],
            "year": (dates or "")[:4] or None,
            "tags": _names(genres),
            "originalLanguage": (
                normalize_language(
                    payload.get("original_language"), allow_unsupported=True
                )
                if payload.get("original_language")
                else None
            ),
            "communityRating": payload.get("vote_average"),
            "trailers": videos,
            "people": people,
            "credits": normalized_credits,
            "provider": "tmdb",
            "providerId": provider_id,
            # This is an internal cache field used by collection derivation;
            # MetadataReadService deliberately exposes only its allowlisted
            # text/fact fields to clients.
            "collectionRef": collection_ref,
            "ids": ids,
            "children": [
                {
                    "type": "season",
                    "season": value.get("season_number"),
                    "id": str(value.get("id")),
                }
                for value in payload.get("seasons", []) or []
                if value.get("id") is not None
                and value.get("season_number") is not None
            ],
            "images": self._images(entity_type, payload),
        }

    def _images(self, entity_type: str, payload: dict) -> list[dict]:
        images = payload.get("images") or {}
        values = []
        for image_type, key in (
            (PRIMARY, "posters"),
            (BACKDROP, "backdrops"),
            (LOGO, "logos"),
        ):
            for image in images.get(key, []) or []:
                path = image.get("file_path")
                if path:
                    language, provider_language = self._canonical_language(
                        image.get("iso_639_1")
                    )
                    values.append(
                        _image(
                            image_type,
                            f"https://image.tmdb.org/t/p/w1280{path}",
                            language=language,
                            provider_language=provider_language,
                            provider="tmdb",
                            source_type=key,
                            score=image.get("vote_average", 0),
                            width=image.get("width", 0),
                            height=image.get("height", 0),
                        )
                    )
        # TMDB calls episode artwork "stills". Stills are primary only for
        # episodes; season artwork must remain poster-only.
        if entity_type == "episode":
            still_path = payload.get("still_path")
            if still_path:
                values.append(
                    _image(
                        PRIMARY,
                        f"https://image.tmdb.org/t/p/w1280{still_path}",
                        provider="tmdb",
                        source_type="still_path",
                        width=payload.get("width", 0),
                        height=payload.get("height", 0),
                    )
                )
            for image in images.get("stills", []) or []:
                path = image.get("file_path")
                if path:
                    language, provider_language = self._canonical_language(
                        image.get("iso_639_1")
                    )
                    values.append(
                        _image(
                            PRIMARY,
                            f"https://image.tmdb.org/t/p/w1280{path}",
                            language=language,
                            provider_language=provider_language,
                            provider="tmdb",
                            source_type="stills",
                            score=image.get("vote_average", 0),
                            width=image.get("width", 0),
                            height=image.get("height", 0),
                        )
                    )
        if entity_type in {"movie", "series", "season", "collection"}:
            present_types = {value["type"] for value in values}
            for image_type, key in (
                (PRIMARY, "poster_path"),
                (BACKDROP, "backdrop_path"),
            ):
                if image_type == BACKDROP and entity_type != "collection":
                    continue
                path = payload.get(key)
                if path and image_type not in present_types:
                    values.append(
                        _image(
                            image_type,
                            f"https://image.tmdb.org/t/p/w1280{path}",
                            provider="tmdb",
                            source_type=key,
                        )
                    )
        return values


class TVDBClient(ProviderClient):
    base_url = "https://api4.thetvdb.com/v4"
    _tls_context = ssl.create_default_context()
    _tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
    _tls_context.maximum_version = ssl.TLSVersion.TLSv1_2
    _tokens: dict[str, tuple[str, float]] = {}
    _lock = threading.Lock()
    _language_catalog_lock = threading.Lock()
    _language_catalog = ProviderLanguageCatalog()
    _language_codes_loaded = False
    _artwork_catalog_lock = threading.Lock()
    _artwork_types: dict[str, tuple[str | None, str]] = {}
    _artwork_types_loaded = False

    def __init__(self, credentials: dict, timeout: float = 20):
        super().__init__(timeout)
        self.credentials = credentials

    def _token(self) -> str:
        key = self.credentials.get("apiKey") or self.credentials.get("value")
        if not key:
            raise ProviderError("TheTVDB API key is empty")
        cache_key = f"{key}:{self.credentials.get('pin', '')}"
        with self._lock:
            cached = self._tokens.get(cache_key)
            if cached and cached[1] > time.time() + 30:
                return cached[0]
        body = {"apikey": key}
        if self.credentials.get("pin"):
            body["pin"] = self.credentials["pin"]
        started = time.monotonic()
        logger.info(
            "metadata provider login start client=%s timeout_seconds=%.1f",
            type(self).__name__,
            self.timeout,
        )
        try:
            if not permitted("tvdb"):
                raise ProviderError("Provider disabled")
            response = httpx.post(
                f"{self.base_url}/login",
                json=body,
                timeout=self.timeout,
                verify=self._tls_context,
            )
            response.raise_for_status()
            token = response.json()["data"]["token"]
            logger.info(
                "metadata provider login complete client=%s status=%s duration_seconds=%.1f",
                type(self).__name__,
                response.status_code,
                time.monotonic() - started,
            )
        except httpx.HTTPStatusError as error:
            observe("tvdb", error.response.status_code)
            logger.warning(
                "metadata provider login failed client=%s duration_seconds=%.1f status=%s",
                type(self).__name__,
                time.monotonic() - started,
                error.response.status_code,
            )
            if error.response.status_code in {401, 403}:
                raise ProviderError(
                    "TheTVDB rejected the API key or subscriber PIN. Use a v4 project API key; user-supported keys also require the matching subscriber PIN."
                ) from error
            raise ProviderError(type(error).__name__) from None
        except (httpx.HTTPError, KeyError, ValueError) as error:
            logger.warning(
                "metadata provider login failed client=%s duration_seconds=%.1f error=%s",
                type(self).__name__,
                time.monotonic() - started,
                type(error).__name__,
            )
            raise ProviderError(type(error).__name__) from None
        with self._lock:
            self._tokens[cache_key] = (token, time.time() + 30 * 24 * 60 * 60)
        return token

    def _get(self, url: str, **kwargs) -> dict:
        return super()._get(url, verify=self._tls_context, **kwargs)

    def _request(self, path: str, params: dict | None = None) -> dict:
        headers = {
            "Authorization": f"Bearer {self._token()}",
            "Accept": "application/json",
        }
        return self._get(f"{self.base_url}{path}", params=params or {}, headers=headers)

    def _language_code(self, locale: str) -> str:
        with self._language_catalog_lock:
            if not self.__class__._language_codes_loaded:
                try:
                    payload = self._request("/languages")
                    values = (
                        payload.get("data", [])
                        if isinstance(payload, dict)
                        else payload
                    )
                    if isinstance(values, dict):
                        values = [values]
                    for value in values if isinstance(values, list) else []:
                        if not isinstance(value, dict):
                            continue
                        provider_code = (
                            str(value.get("id") or value.get("shortCode") or "")
                            .strip()
                            .lower()
                        )
                        short_code = str(value.get("shortCode") or "").strip().lower()
                        canonical = _catalog_language_tag(
                            provider_code, value.get("name"), short_code
                        )
                        if provider_code and canonical:
                            self.__class__._language_catalog.register(
                                provider_code, canonical
                            )
                            if short_code:
                                self.__class__._language_catalog.register(
                                    short_code, canonical
                                )
                except ProviderError:
                    logger.warning(
                        "TVDB language catalog unavailable; using locale fallback"
                    )
                self.__class__._language_codes_loaded = True
        # Keep unknown locale values intact when the provider catalog cannot
        # resolve them. This lets newly supported locales pass through
        # without another provider-specific hard-coded table.
        return self._language_catalog.provider(_normalize_language_tag(locale))

    def _language_code_for_artwork(self, value: str | None) -> str | None:
        if not value:
            return None
        self._language_code(value)
        return self._language_catalog.canonical(value)

    def _load_artwork_types(self) -> None:
        with self._artwork_catalog_lock:
            if self.__class__._artwork_types_loaded:
                return
            try:
                payload = self._request("/artwork/types")
                values = (
                    payload.get("data", []) if isinstance(payload, dict) else payload
                )
                for value in values if isinstance(values, list) else []:
                    if not isinstance(value, dict) or value.get("id") is None:
                        continue
                    name = str(value.get("name") or value.get("slug") or "").lower()
                    record_type = str(value.get("recordType") or "").lower()
                    image_type = None
                    if "poster" in name:
                        image_type = PRIMARY
                    elif "background" in name:
                        image_type = BACKDROP
                    elif "clearlogo" in name or "clear logo" in name:
                        image_type = LOGO
                    elif "banner" in name:
                        image_type = BANNER
                    elif record_type == "episode" and "screencap" in name:
                        image_type = PRIMARY
                    self.__class__._artwork_types[str(value["id"])] = (
                        image_type,
                        record_type,
                    )
            except ProviderError:
                logger.warning(
                    "TVDB artwork type catalog unavailable; using payload fallback"
                )
            self.__class__._artwork_types_loaded = True

    def _artwork_type(self, entity_type: str, artwork: dict) -> str | None:
        self._load_artwork_types()
        key = str(artwork.get("type", ""))
        if key in self._artwork_types:
            image_type, record_type = self._artwork_types[key]
            expected_record_type = (
                "list" if entity_type == "collection" else entity_type
            )
            return (
                image_type
                if not record_type or record_type == expected_record_type
                else None
            )
        return _fallback_tvdb_image_type(entity_type, artwork)

    def test(self) -> None:
        # Use a catalog endpoint rather than a hard-coded media ID. The v4
        # catalog can legitimately omit legacy IDs such as series/1.
        self._request("/languages")

    def search(self, entity_type: str, query: str) -> list[dict]:
        payload = self._request(
            "/search",
            params={
                "query": query,
                "type": "movie" if entity_type == "movie" else "series",
            },
        )
        values = []
        for value in payload.get("data", []) or []:
            identifier = (
                value.get("tvdb_id") or value.get("objectID") or value.get("id")
            )
            if identifier:
                values.append(
                    {
                        "provider": "tvdb",
                        "providerId": str(identifier),
                        "title": value.get("name") or value.get("title"),
                        "year": value.get("year"),
                        "overview": value.get("overview")
                        or value.get("overview_translated"),
                    }
                )
        return values

    def lists(self, page: int = 0) -> list[dict]:
        payload = self._request("/lists", params={"page": page} if page else {})
        return payload.get("data") or []

    def list_details(self, list_id: str) -> dict:
        return self._request(f"/lists/{quote(list_id)}/extended")

    def details(self, entity_type: str, provider_id: str, locale: str) -> dict:
        return self.details_all_locales(entity_type, provider_id, [locale])[locale]

    def details_all_locales(
        self, entity_type: str, provider_id: str, locales: list[str]
    ) -> dict[str, dict]:
        endpoint = {
            "series": "series",
            "episode": "episodes",
            "season": "seasons",
            "movie": "movies",
            "collection": "lists",
        }.get(entity_type, "series")
        payload = self._request(f"/{endpoint}/{quote(provider_id)}/extended")
        # TheTVDB extended endpoint is not reliably English by default. Ask
        # for the requested translation explicitly, including English, so a
        # response cached under `en` cannot contain the provider's default
        # language.
        values = {locale: copy.deepcopy(payload) for locale in locales}

        def fetch_translation(locale: str):
            translated = self._request(
                f"/{endpoint}/{quote(provider_id)}/translations/{quote(self._language_code(locale))}"
            )
            return locale, translated.get("data")

        workers = min(8, len(locales))
        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            futures = {
                executor.submit(fetch_translation, locale): locale
                for locale in locales
                if locale
            }
            for future in as_completed(futures):
                locale = futures[future]
                try:
                    _, translation = future.result()
                    values[locale]["translation"] = translation
                except ProviderError as error:
                    logger.debug(
                        "TVDB translation unavailable provider_id=%s entity_type=%s locale=%s error=%s",
                        provider_id,
                        entity_type,
                        locale,
                        type(error).__name__,
                    )
        return values

    def series_hierarchy(self, provider_id: str, season_type: str = "default") -> dict:
        """Fetch a series and all episode identities from TVDB's hierarchy API."""
        extended = self._request(f"/series/{quote(provider_id)}/extended")
        episodes = []
        page = 0
        while True:
            payload = self._request(
                f"/series/{quote(provider_id)}/episodes/{quote(season_type)}",
                params={"page": page},
            )
            data = payload.get("data") or {}
            episodes.extend(data.get("episodes") or [])
            links = payload.get("links") or {}
            if not links.get("next"):
                break
            page += 1
        return {"extended": extended, "episodes": episodes}

    def normalize(self, entity_type: str, provider_id: str, payload: dict) -> dict:
        data = payload.get("data", payload)
        translation = payload.get("translation") or {}
        ids = []
        linked_providers: set[str] = set()
        for remote in data.get("remoteIds", []) or data.get("remote_ids", []) or []:
            source = str(
                remote.get("sourceName")
                or remote.get("sourceInfo")
                or remote.get("type")
                or ""
            ).lower()
            value = remote.get("id") or remote.get("value")
            if not value:
                continue
            # TVDB labels this source as ``TheMovieDB.com`` in its v4
            # responses (rather than the literal ``tmdb``).  Accept both
            # spellings, but only attach TMDB as a secondary identity for
            # series roots; TVDB remains authoritative for the hierarchy.
            if entity_type == "series" and (
                "tmdb" in source or "themoviedb" in source or "movie database" in source
            ):
                if "tmdb" in linked_providers:
                    continue
                linked_providers.add("tmdb")
                ids.append(
                    {
                        "provider": "tmdb",
                        "identifierType": entity_type,
                        "id": str(value),
                    }
                )
            elif "imdb" in source:
                if "imdb" in linked_providers:
                    continue
                linked_providers.add("imdb")
                ids.append(
                    {"provider": "imdb", "identifierType": "imdb", "id": str(value)}
                )
        genres = data.get("genres") or data.get("tags") or []
        dates = (
            data.get("firstAired") or data.get("lastAired") or data.get("releaseDate")
        )
        trailers = _normalize_trailers(
            data.get("trailers") or data.get("videos") or [], "tvdb"
        )
        for trailer in trailers:
            if trailer.get("language"):
                trailer["language"] = (
                    self._language_code_for_artwork(str(trailer["language"]))
                    or trailer["language"]
                )
        normalized_credits = {"cast": [], "crew": []}
        people = []
        for order, person in enumerate(
            data.get("characters", []) or data.get("people", []) or []
        ):
            if not isinstance(person, dict):
                continue
            image = person.get("image") or person.get("imageUrl")
            role = person.get("role") or person.get("character")
            department = (
                person.get("department")
                or person.get("peopleType")
                or person.get("type")
            )
            kind = str(
                person.get("creditType")
                or person.get("type")
                or person.get("peopleType")
                or ""
            ).lower()
            credit_type = (
                "crew"
                if person.get("job")
                or any(
                    value in kind
                    for value in ("crew", "director", "writer", "producer")
                )
                else "cast"
            )
            entry = {
                "id": str(person.get("id")) if person.get("id") is not None else None,
                "name": person.get("name") or person.get("personName"),
                "role": role or person.get("job"),
                "department": department,
                "creditType": credit_type,
                "order": person.get("sort") or person.get("order") or order,
            }
            if image:
                entry["imageUrl"] = image
            if entry["name"]:
                normalized_credits[credit_type].append(entry)
                people.append(entry)
        images, extra_images = _tvdb_images(
            entity_type, data, self._language_code_for_artwork, self._artwork_type
        )
        overview_translations = data.get("overviewTranslations") or []
        translated_overview = next(
            (
                value.get("overview")
                for value in overview_translations
                if isinstance(value, dict)
                and not is_language_code_placeholder(value.get("overview"))
                and value.get("overview")
            ),
            None,
        )
        overview = next(
            (
                value
                for value in (
                    translation.get("overview"),
                    data.get("overview"),
                    translated_overview,
                )
                if value and not is_language_code_placeholder(value)
            ),
            None,
        )
        description = next(
            (
                value
                for value in (translation.get("overview"), data.get("overview"))
                if value and not is_language_code_placeholder(value)
            ),
            None,
        )
        return {
            "title": translation.get("name") or data.get("name") or data.get("title"),
            "overview": overview,
            "description": description,
            "date": dates or None,
            "firstAired": data.get("firstAired"),
            "lastAired": data.get("lastAired"),
            "airTime": (
                data.get("airs", {}).get("time")
                if isinstance(data.get("airs"), dict)
                else data.get("airTime")
            ),
            "status": _name(data.get("status")),
            "studios": _names(data.get("studios")),
            "networks": _names(data.get("networks") or data.get("network")),
            "productionCompanies": _names(
                data.get("productionCompanies") or data.get("companies")
            ),
            "runtimeMinutes": data.get("averageRuntime") or data.get("runtime"),
            "seasonNumber": (
                data.get("seasonNumber")
                if data.get("seasonNumber") is not None
                else (
                    data.get("number")
                    if entity_type == "season"
                    else data.get("season")
                )
            ),
            "episodeNumber": (
                data.get("number")
                if entity_type == "episode"
                else data.get("episodeNumber")
            ),
            "originalCountry": _name(
                data.get("originalCountry") or data.get("originalCountryName")
            ),
            "year": str(data.get("year") or dates or "")[:4] or None,
            "tags": _names(genres),
            "originalLanguage": (
                normalize_language(
                    _catalog_language_tag(str(data.get("originalLanguage") or "")),
                    allow_unsupported=True,
                )
                if data.get("originalLanguage")
                else None
            ),
            "trailers": trailers,
            "people": people,
            "credits": normalized_credits,
            "provider": "tvdb",
            "providerId": provider_id,
            "ids": ids,
            "children": _tvdb_children(data),
            "images": images,
            "extraImages": extra_images,
        }


class MusicBrainzClient(ProviderClient):
    base_url = "https://musicbrainz.org/ws/2"
    _request_interval_seconds = 1.0
    _lock = threading.Lock()
    _last_request = 0.0

    def test(self) -> None:
        self._request("/artist/00000000-0000-0000-0000-000000000000")

    @classmethod
    def _wait_for_request_slot(cls, minimum_delay: float = 0.0) -> None:
        """Throttle every MusicBrainz attempt, including retries.

        MusicBrainz applies its request-rate limit to retries too.  The
        generic provider retry loop used to sleep independently, allowing
        concurrent workers to send retry attempts back-to-back even though
        the initial requests were serialized.
        """
        with cls._lock:
            elapsed = time.monotonic() - cls._last_request
            wait = max(
                max(0.0, float(minimum_delay)),
                cls._request_interval_seconds - elapsed,
            )
            if wait > 0:
                time.sleep(wait)
            cls._last_request = time.monotonic()

    def _request(self, path: str, params: dict | None = None) -> dict:
        self.__class__._wait_for_request_slot()
        params = dict(params or {})
        params["fmt"] = "json"
        return self._get(
            f"{self.base_url}{path}",
            params=params,
            headers={
                "User-Agent": f"ZenStream/{__version__}",
                "Accept": "application/json",
            },
            retry_wait=self.__class__._wait_for_request_slot,
        )

    @staticmethod
    def _lookup_includes(entity_type: str) -> str:
        """Return only the include parameters supported by each MB resource."""
        return {
            "artist": "aliases+tags",
            "release": "artist-credits+labels+recordings+release-groups+media+discids+isrcs+tags",
            "release_group": "artist-credits+tags",
            "track": "artist-credits+isrcs+tags",
            "recording": "artist-credits+isrcs+tags",
            "work": "aliases+tags",
        }.get(entity_type, "tags")

    def details(self, entity_type: str, provider_id: str, locale: str) -> dict:
        endpoint = {
            "artist": "artist",
            "release": "release",
            "release_group": "release-group",
            "track": "recording",
            "recording": "recording",
            "work": "work",
        }.get(entity_type, "release")
        includes = self._lookup_includes(entity_type)
        if endpoint == "artist" and (needs_links()):
            includes += "+url-rels"
        payload = self._request(
            f"/{endpoint}/{quote(provider_id)}",
            {"inc": includes},
        )
        if endpoint in {"release", "release-group"} and permitted("coverartarchive"):
            try:
                payload["_coverArt"] = self._get(
                    f"https://coverartarchive.org/{endpoint}/{quote(provider_id)}",
                    headers={"Accept": "application/json"},
                    follow_redirects=True,
                )
            except ProviderError:
                payload["_coverArt"] = {}
        return payload

    def details_all_locales(
        self, entity_type: str, provider_id: str, locales: list[str]
    ) -> dict[str, dict]:
        """Fetch one locale-neutral MusicBrainz document for the batch.

        MusicBrainz recording/release documents are not localized in the same
        way as TMDB/TVDB documents.  Repeating the identical request for every
        configured ZenStream locale both wastes the provider's one-request-per
        second allowance and made large music scans appear stalled.
        """
        if not locales:
            return {}
        payload = self.details(entity_type, provider_id, locales[0])
        return {locale: copy.deepcopy(payload) for locale in locales}

    @staticmethod
    def _escape_search_value(value: object) -> str:
        """Escape one value for MusicBrainz's Lucene-style search syntax."""
        text = str(value or "").strip()
        # Keep the escaping deliberately small and explicit.  These are the
        # Lucene operators accepted by MusicBrainz's indexed search syntax;
        # escaping them prevents album names such as ``A+B (Live)`` from
        # changing the meaning of the query.
        return re.sub(r'([+\-\&\|!(){}\[\]^"~*?:\\/])', r"\\\1", text)

    @classmethod
    def _fielded_search_query(cls, fields: list[tuple[str, object]]) -> str:
        values = []
        for field, value in fields:
            text = str(value or "").strip()
            if not text:
                continue
            values.append(f'{field}:"{cls._escape_search_value(text)}"')
        return " AND ".join(values)

    @staticmethod
    def _search_artist_credits(value: dict) -> list[dict]:
        credits = []
        for credit in value.get("artist-credit", []) or []:
            if not isinstance(credit, dict):
                continue
            artist = credit.get("artist") or {}
            if not isinstance(artist, dict):
                continue
            if not artist.get("id") and not artist.get("name"):
                continue
            credits.append(
                {
                    "id": artist.get("id"),
                    "name": artist.get("name"),
                    "joinPhrase": credit.get("joinphrase"),
                }
            )
        return credits

    def _search(self, endpoint: str, query: str) -> list[dict]:
        payload = self._request(f"/{endpoint}", {"query": query, "limit": 10})
        values = payload.get(f"{endpoint}s", []) or []
        results = []
        for value in values:
            if not isinstance(value, dict) or not value.get("id"):
                continue
            credits = self._search_artist_credits(value)
            result = {
                "provider": "musicbrainz",
                "providerId": str(value["id"]),
                "title": value.get("name") or value.get("title"),
                "year": str(value.get("first-release-date") or value.get("date") or "")[
                    :4
                ]
                or None,
                "artists": credits,
                "artistIds": [
                    str(credit["id"]) for credit in credits if credit.get("id")
                ],
                "score": value.get("score"),
            }
            if endpoint == "release":
                result["releaseGroupId"] = (value.get("release-group") or {}).get("id")
            results.append(result)
        return results

    def search_releases(
        self,
        album: str,
        artist: str | None = None,
        year: str | None = None,
    ) -> list[dict]:
        """Search releases with separate album, artist, and year fields."""
        query = self._fielded_search_query(
            [("release", album), ("artistname", artist), ("date", year)]
        )
        return self._search("release", query)

    def search_recordings(
        self,
        title: str,
        artist: str | None = None,
        album: str | None = None,
        year: str | None = None,
        duration_seconds: float | None = None,
    ) -> list[dict]:
        """Search recordings using all trustworthy local track context."""
        fields: list[tuple[str, object]] = [
            ("recording", title),
            ("artistname", artist),
            ("release", album),
            ("firstreleasedate", year),
        ]
        if duration_seconds is not None:
            try:
                duration_ms = int(round(float(duration_seconds) * 1000))
            except (TypeError, ValueError):
                duration_ms = None
            if duration_ms is not None and duration_ms >= 0:
                fields.append(("dur", duration_ms))
        return self._search("recording", self._fielded_search_query(fields))

    def search(self, entity_type: str, query: str) -> list[dict]:
        """Retain the generic provider interface for legacy callers.

        Music-specific callers should use ``search_releases`` or
        ``search_recordings`` so album and track context is represented as
        independent indexed fields.
        """
        if entity_type == "release":
            return self.search_releases(query)
        if entity_type in {"track", "recording"}:
            return self.search_recordings(query)
        endpoint = "artist" if entity_type == "artist" else "release"
        return self._search(
            endpoint,
            self._fielded_search_query(
                [("artist" if endpoint == "artist" else "release", query)]
            ),
        )

    @staticmethod
    def normalize(entity_type: str, provider_id: str, payload: dict) -> dict:
        def duration_seconds(value) -> float | None:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                return None
            return parsed / 1000.0 if parsed >= 0 else None

        images = []
        extra_images = []
        if entity_type in {"release", "release_group"}:
            archive_key = payload.get("cover-art-archive") or {}
            endpoint = "release-group" if entity_type == "release_group" else "release"
            cover_art = payload.get("_coverArt") or {}
            for artwork in cover_art.get("images", []) or []:
                image_type = PRIMARY if artwork.get("front") else None
                image_url = artwork.get("image") or artwork.get("thumbnails", {}).get(
                    "500"
                )
                if not image_url:
                    continue
                value = (
                    _image(
                        image_type,
                        image_url,
                        provider="musicbrainz",
                        source_type=", ".join(artwork.get("types", []) or [])
                        or "cover-art",
                        width=artwork.get("width", 0),
                        height=artwork.get("height", 0),
                    )
                    if image_type
                    else {
                        "sourceType": ", ".join(artwork.get("types", []) or [])
                        or "cover-art",
                        "url": image_url,
                        "provider": "musicbrainz",
                    }
                )
                (images if image_type else extra_images).append(value)
            if not images and (archive_key.get("front") or entity_type == "release"):
                images.append(
                    _image(
                        PRIMARY,
                        f"https://coverartarchive.org/{endpoint}/{quote(provider_id)}/front-500",
                        provider="musicbrainz",
                        source_type="front",
                        width=500,
                    )
                )
        external_ids = []
        for relationship in (
            payload.get("relations", []) or payload.get("relationships", []) or []
        ):
            url = relationship.get("url") if isinstance(relationship, dict) else None
            resource = url.get("resource") if isinstance(url, dict) else None
            if not isinstance(resource, str):
                continue
            try:
                parsed = urlsplit(resource)
            except ValueError:
                continue
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                continue
            hostname = parsed.hostname.removesuffix(".").removeprefix("www.")
            provider_pattern = _MUSICBRAINZ_RELATIONSHIP_ID_PATTERNS.get(hostname)
            if provider_pattern is None:
                continue
            provider, path_pattern = provider_pattern
            match = path_pattern.match(parsed.path)
            if not match:
                continue
            external_ids.append(
                {
                    "provider": provider,
                    "identifierType": entity_type,
                    "id": match.group(1),
                }
            )
        date = payload.get("first-release-date") or payload.get("date")
        tags = _names(payload.get("tags"))
        release_group = payload.get("release-group") or payload.get("release_group")
        album_type = None
        album_secondary_types: list[str] = []
        if entity_type in {"release", "release_group"}:
            type_sources = [
                value for value in (release_group, payload) if isinstance(value, dict)
            ]
            for source in type_sources:
                if not album_type:
                    candidate = (
                        source.get("primary-type")
                        or source.get("primaryType")
                        or source.get("type")
                    )
                    if candidate:
                        album_type = str(candidate).strip() or None
                secondary = source.get("secondary-types") or source.get(
                    "secondaryTypes"
                )
                if isinstance(secondary, (list, tuple)):
                    values = secondary
                elif secondary:
                    values = [secondary]
                else:
                    values = []
                for value in values:
                    normalized = str(value).strip()
                    if normalized and normalized.casefold() not in {
                        existing.casefold() for existing in album_secondary_types
                    }:
                        album_secondary_types.append(normalized)

        def artist_credits(values) -> list[dict]:
            credits = []
            for value in values or []:
                if not isinstance(value, dict):
                    continue
                artist = value.get("artist") or {}
                if artist.get("id") or artist.get("name"):
                    credits.append(
                        {
                            "id": artist.get("id"),
                            "name": artist.get("name"),
                            "joinPhrase": value.get("joinphrase"),
                        }
                    )
            return credits

        credits = artist_credits(payload.get("artist-credit"))

        def work_ids(value) -> list[str]:
            if not isinstance(value, dict):
                return []
            result = []
            for work in value.get("works", []) or []:
                if isinstance(work, dict) and work.get("id"):
                    result.append(str(work["id"]))
            for relation in value.get("relations", []) or value.get(
                "relationships", []
            ):
                if not isinstance(relation, dict):
                    continue
                if str(relation.get("target-type") or "").lower() != "work":
                    continue
                target = relation.get("work") or relation.get("target")
                if isinstance(target, dict) and target.get("id"):
                    result.append(str(target["id"]))
                elif isinstance(target, str) and target.strip():
                    result.append(target.strip())
            return list(dict.fromkeys(result))

        tracks = []
        for medium in payload.get("media", []) or []:
            for position, track in enumerate(medium.get("tracks", []) or [], start=1):
                recording = track.get("recording") or {}
                length = track.get("length") or recording.get("length")
                track_value = {
                    "id": recording.get("id") or track.get("id"),
                    "title": track.get("title") or recording.get("title"),
                    "position": track.get("position") or position,
                    "disc": medium.get("position"),
                    "length": length,
                    "durationSeconds": duration_seconds(length),
                }
                track_credits = artist_credits(
                    recording.get("artist-credit") or track.get("artist-credit")
                )
                if track_credits:
                    track_value["artists"] = track_credits
                    track_value["contributingArtists"] = track_credits
                track_work_ids = work_ids(recording) or work_ids(track)
                if track_work_ids:
                    track_value["workIds"] = track_work_ids
                tracks.append(track_value)
        if entity_type == "track" and not tracks:
            length = payload.get("length")
            tracks = [
                {
                    "id": provider_id,
                    "title": payload.get("title") or payload.get("name"),
                    "position": payload.get("position"),
                    "length": length,
                    "durationSeconds": duration_seconds(length),
                    "artists": credits,
                    "contributingArtists": credits,
                }
            ]
        label_names = []
        for label_info in payload.get("label-info", []) or []:
            label = (
                (label_info.get("label") or {}) if isinstance(label_info, dict) else {}
            )
            name = label.get("name") if isinstance(label, dict) else None
            if name:
                label_names.append(str(name))
        primary_identifier_type = {
            "artist": "artist",
            "release": "release",
            "release_group": "release_group",
            "track": "recording",
            "recording": "recording",
            "work": "work",
        }.get(entity_type, entity_type)
        provider_ids = [
            {
                "provider": "musicbrainz",
                "identifierType": primary_identifier_type,
                "id": provider_id,
            }
        ]
        if isinstance(release_group, dict) and release_group.get("id"):
            provider_ids.append(
                {
                    "provider": "musicbrainz",
                    "identifierType": "release_group",
                    "id": str(release_group["id"]),
                }
            )
        if entity_type in {"track", "recording"}:
            provider_ids.extend(
                {
                    "provider": "musicbrainz",
                    "identifierType": "work",
                    "id": value,
                }
                for value in work_ids(payload)
            )
        provider_ids.extend(external_ids)
        releases = payload.get("releases", []) or []
        first_release = (
            releases[0] if releases and isinstance(releases[0], dict) else {}
        )
        track_duration = (
            tracks[0].get("durationSeconds")
            if entity_type in {"track", "recording"} and tracks
            else None
        )
        result = {
            "title": payload.get("name") or payload.get("title"),
            "overview": None,
            "description": None,
            "date": date,
            "releaseDate": date,
            "year": str(date or "")[:4] or None,
            "tags": tags,
            "originalLanguage": None,
            "albumArtist": credits[0]["name"] if credits else None,
            "artists": credits,
            "contributingArtists": credits,
            "album": first_release.get("title") or first_release.get("name"),
            "albumId": first_release.get("id"),
            "albumType": album_type,
            "albumSecondaryTypes": album_secondary_types,
            "label": ", ".join(dict.fromkeys(label_names)) or None,
            "durationSeconds": track_duration,
            "tracks": tracks,
            "provider": "musicbrainz",
            "providerId": provider_id,
            "ids": provider_ids,
            "images": images,
            "extraImages": extra_images,
        }
        return result


def _fallback_tvdb_image_type(entity_type: str, artwork: dict) -> str | None:
    raw_type = artwork.get("type", "")
    kind = str(raw_type).lower()
    if any(value in kind for value in ("background", "backdrop")):
        return BACKDROP
    if any(value in kind for value in ("clearlogo", "clear logo", "logo")):
        return LOGO
    if any(value in kind for value in ("banner", "thumbnail", "thumb")):
        return BANNER
    if entity_type == "episode" and any(
        value in kind for value in ("still", "episode", "screencap")
    ):
        return PRIMARY
    if any(
        value in kind
        for value in ("poster", "series", "movie", "season", "box", "cover")
    ):
        return PRIMARY
    width = artwork.get("width") or 0
    height = artwork.get("height") or 0
    return BANNER if width and height and float(width) / float(height) > 1.45 else None


def _tvdb_images(
    entity_type: str, data: dict, normalize_language=None, normalize_type=None
) -> tuple[list[dict], list[dict]]:
    values = []
    extras = []
    for artwork in data.get("artworks", []) or data.get("artwork", []) or []:
        url = (
            artwork.get("image") or artwork.get("thumbnail") or artwork.get("imageUrl")
        )
        if not url:
            continue
        raw_type = artwork.get("type", "")
        image_type = (
            normalize_type(entity_type, artwork)
            if normalize_type
            else _fallback_tvdb_image_type(entity_type, artwork)
        )
        provider_language = artwork.get("language") or artwork.get("lang")
        language = provider_language
        if normalize_language:
            language = normalize_language(language)
        if image_type:
            value = _image(
                image_type,
                url,
                language=language,
                provider_language=provider_language,
                provider="tvdb",
                source_type=str(raw_type),
                score=artwork.get("score", 0),
                width=artwork.get("width", 0),
                height=artwork.get("height", 0),
            )
        else:
            value = {
                "sourceType": str(raw_type),
                "url": url,
                "provider": "tvdb",
                "language": language,
                "score": artwork.get("score", 0) or 0,
                "width": artwork.get("width", 0) or 0,
                "height": artwork.get("height", 0) or 0,
            }
            if (
                provider_language
                and str(provider_language).lower() != str(language or "").lower()
            ):
                value["providerLanguage"] = provider_language
        (values if image_type else extras).append(value)
    if data.get("image") and entity_type in {"series", "season", "episode", "movie"}:
        values.append(
            _image(PRIMARY, data["image"], provider="tvdb", source_type="image")
        )
    return values, extras


def _tvdb_children(data: dict) -> list[dict]:
    values = []
    for season in data.get("seasons", []) or []:
        season_number = season.get("seasonNumber")
        if season_number is None:
            season_number = season.get("number")
        if season.get("id") is not None and season_number is not None:
            values.append(
                {"type": "season", "season": season_number, "id": str(season["id"])}
            )
    for episode in data.get("episodes", []) or []:
        season_number = episode.get("seasonNumber")
        if season_number is None:
            season_number = episode.get("season")
        episode_number = episode.get("number")
        if episode_number is None:
            episode_number = episode.get("episodeNumber")
        if (
            episode.get("id") is not None
            and season_number is not None
            and episode_number is not None
        ):
            values.append(
                {
                    "type": "episode",
                    "season": season_number,
                    "episode": episode_number,
                    "id": str(episode["id"]),
                }
            )
    return values


class _ReservedFetchLock:
    """Reserve a keyed lock before a caller enters its context."""

    def __init__(self, owner, key, lock):
        self.owner = owner
        self.key = key
        self.lock = lock

    def __enter__(self):
        self.lock.acquire()
        with self.owner._fetch_locks_guard:
            remaining = self.owner._fetch_lock_reservations.get(self.key, 0) - 1
            if remaining > 0:
                self.owner._fetch_lock_reservations[self.key] = remaining
            else:
                self.owner._fetch_lock_reservations.pop(self.key, None)
        return self.lock

    def __exit__(self, exc_type, exc_value, traceback):
        self.lock.release()

    def locked(self) -> bool:
        return self.lock.locked()


class MetadataService:
    MAX_FETCH_LOCKS = 8192
    MAX_TVDB_HIERARCHIES = 256
    _fetch_locks_guard = threading.Lock()
    _fetch_locks: dict[tuple[str, str, str, str], threading.Lock] = {}
    _fetch_lock_last_used: dict[tuple[str, str, str, str], float] = {}
    _fetch_lock_reservations: dict[tuple[str, str, str, str], int] = {}

    def __init__(self):
        self.credentials = MetadataCredentials()
        self.cache = MetadataCache()
        self._tvdb_hierarchies: dict[str, dict] = {}
        self._clients = {}
        self._clients_lock = threading.Lock()
        self._scan_cache: dict | None = None
        self._scan_cache_lock: threading.Lock | None = None
        self._scan_cache_inflight: dict | None = None

    def set_scan_cache(
        self,
        cache: dict | None,
        lock: threading.Lock | None,
        inflight: dict | None = None,
    ) -> None:
        """Use a bounded cache shared by the album workers of one scan."""
        self._scan_cache = cache
        self._scan_cache_lock = lock
        self._scan_cache_inflight = inflight

    def _scan_cache_get(self, key: tuple):
        cache = self._scan_cache
        lock = self._scan_cache_lock
        if cache is None or lock is None:
            return None
        with lock:
            return cache.get(key)

    def _scan_cache_put(self, key: tuple, value) -> None:
        cache = self._scan_cache
        lock = self._scan_cache_lock
        if cache is None or lock is None:
            return
        with lock:
            cache[key] = value
            while len(cache) > 4096:
                cache.pop(next(iter(cache)))

    def _scan_cache_resolve(self, key: tuple, operation):
        """Resolve one provider payload once while allowing other keys to run."""
        cache = self._scan_cache
        lock = self._scan_cache_lock
        inflight = self._scan_cache_inflight
        if cache is None or lock is None or inflight is None:
            return operation()
        owner = False
        event = None
        with lock:
            entry = cache.get(key)
            if entry is not None:
                state, value = entry
                if state == "not_found":
                    raise ProviderNotFoundError(str(value))
                return copy.deepcopy(value)
            event = inflight.get(key)
            if event is None:
                event = threading.Event()
                inflight[key] = event
                owner = True
        if not owner:
            event.wait()
            return self._scan_cache_resolve(key, operation)
        try:
            value = operation()
        except ProviderNotFoundError as error:
            with lock:
                cache[key] = ("not_found", str(error))
                while len(cache) > 4096:
                    cache.pop(next(iter(cache)))
                if inflight.get(key) is event:
                    inflight.pop(key, None)
                    event.set()
            raise
        except BaseException:
            with lock:
                if inflight.get(key) is event:
                    inflight.pop(key, None)
                    event.set()
            raise
        with lock:
            cache[key] = ("ok", copy.deepcopy(value))
            while len(cache) > 4096:
                cache.pop(next(iter(cache)))
            if inflight.get(key) is event:
                inflight.pop(key, None)
                event.set()
        return value

    @staticmethod
    def language_options() -> list[dict[str, object]]:
        """Return the stable ZenStream language registry.

        Provider catalogs remain request-code adapters; they must not change
        which locales ZenStream advertises or stores.
        """
        return registry_language_options()

    @classmethod
    def _lock_for(
        cls, provider: str, entity_type: str, provider_id: str, locale: str
    ) -> _ReservedFetchLock:
        key = (provider, entity_type, provider_id, locale or "en")
        with cls._fetch_locks_guard:
            lock = cls._fetch_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                cls._fetch_locks[key] = lock
            cls._fetch_lock_last_used[key] = time.monotonic()
            cls._fetch_lock_reservations[key] = (
                cls._fetch_lock_reservations.get(key, 0) + 1
            )
            cls._prune_fetch_locks_locked()
            return _ReservedFetchLock(cls, key, lock)

    @classmethod
    def _prune_fetch_locks_locked(cls) -> None:
        if len(cls._fetch_locks) <= cls.MAX_FETCH_LOCKS:
            return
        candidates = sorted(
            cls._fetch_locks,
            key=lambda key: cls._fetch_lock_last_used.get(key, 0.0),
        )
        for key in candidates:
            if len(cls._fetch_locks) <= cls.MAX_FETCH_LOCKS // 2:
                break
            lock = cls._fetch_locks.get(key)
            if (
                lock is None
                or lock.locked()
                or cls._fetch_lock_reservations.get(key, 0) > 0
            ):
                continue
            cls._fetch_locks.pop(key, None)
            cls._fetch_lock_last_used.pop(key, None)

    @classmethod
    def prune_fetch_locks(cls) -> None:
        with cls._fetch_locks_guard:
            cls._prune_fetch_locks_locked()

    def client(self, provider: str):
        clients = getattr(self, "_clients", None)
        if clients is None:
            clients = self._clients = {}
            self._clients_lock = threading.Lock()
        with self._clients_lock:
            plugin = PLUGINS.get(provider)
            if not plugin or not plugin.primary or not permitted(provider):
                raise ProviderError("Unsupported or disabled metadata provider")
            generation = generations[provider]
            if not hasattr(self, "_versions"):
                self._versions = {}
            if provider in clients and self._versions.get(provider, 0) == generation:
                return clients[provider]
            credential, kind = (
                self.credentials.read_with_type(provider)
                if plugin.types
                else ({}, "built_in")
            )
            if plugin.types and not credential:
                clients.pop(provider, None)
                raise ProviderError(f"{provider.upper()} is not configured")
            client = plugin.factory(credential, kind)
            client.plugin_generation = generation
            client.plugin_id = provider
            clients[provider] = client
            self._versions[provider] = generation
            return client

    def test(
        self,
        provider: str,
        credential: dict | None = None,
        credential_type: str = "api_key",
    ) -> None:
        plugin = PLUGINS.get(provider)
        if not plugin or not plugin.primary or not permitted(provider):
            raise ProviderError("Unsupported or disabled provider")
        client = (
            plugin.factory(credential, credential_type)
            if credential
            else self.client(provider)
        )
        client.plugin_id = provider
        client.plugin_generation = generations[provider]
        client.test()
        observe(provider, 200)

    def fetch(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        force: bool = False,
    ) -> dict:
        return self.fetch_locales(
            provider, entity_type, provider_id, [locale], force=force
        )[locale]

    def fetch_locales(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locales: list[str],
        force: bool = False,
        *,
        project: bool = True,
        cache=None,
        target_entity_id: str | None = None,
        batch_cache_writes: bool = False,
    ) -> dict[str, dict]:
        cache_store = cache or self.cache
        locales = list(dict.fromkeys(locales))
        if not locales:
            return {}
        locks = [
            self._lock_for(provider, entity_type, provider_id, locale)
            for locale in sorted(locales)
        ]
        with ExitStack() as stack:
            for lock in locks:
                stack.enter_context(lock)
            values = {}
            missing = []
            prior_artists = {}
            shared_locales = []
            for locale in locales:
                cached = cache_store.get(provider, entity_type, provider_id, locale)
                if (
                    provider == "musicbrainz"
                    and entity_type == "artist"
                    and isinstance(cached, dict)
                ):
                    prior_artists[locale] = cached
                if cached and not force and not cached.pop("_stale", False):
                    values[locale] = cached
                elif not force:
                    shared = self._scan_cache_get(
                        ("document", provider, entity_type, provider_id, locale)
                    )
                    if shared is not None:
                        state, value = shared
                        if state == "not_found":
                            raise ProviderNotFoundError(str(value))
                        values[locale] = copy.deepcopy(value)
                        cache_store.put(
                            provider, entity_type, provider_id, locale, value
                        )
                        shared_locales.append(locale)
                    else:
                        missing.append(locale)
                else:
                    missing.append(locale)
            if not missing:
                if project and shared_locales:
                    from app.metadata_services import MetadataSearchProjection

                    projection = MetadataSearchProjection(cache_store.db)
                    for locale in shared_locales:
                        projection.project(
                            provider,
                            entity_type,
                            provider_id,
                            locale,
                            values[locale],
                            target_entity_id=target_entity_id,
                        )
                return values
            logger.debug(
                "metadata fetch provider=%s entity_type=%s provider_id=%s locales=%s force=%s",
                provider,
                entity_type,
                provider_id,
                missing,
                force,
            )
            client = self.client(provider)

            def fetch_provider_payloads():
                if hasattr(client, "details_all_locales"):
                    return client.details_all_locales(entity_type, provider_id, missing)
                return {
                    locale: client.details(entity_type, provider_id, locale)
                    for locale in missing
                }

            try:
                payloads = self._scan_cache_resolve(
                    (
                        "provider_payload",
                        provider,
                        entity_type,
                        provider_id,
                        tuple(missing),
                    ),
                    fetch_provider_payloads,
                )
            except Exception as error:
                logger.exception(
                    "metadata fetch failed provider=%s entity_type=%s provider_id=%s locales=%s",
                    provider,
                    entity_type,
                    provider_id,
                    missing,
                )
                if isinstance(error, ProviderNotFoundError):
                    for locale in missing:
                        self._scan_cache_put(
                            ("document", provider, entity_type, provider_id, locale),
                            ("not_found", str(error)),
                        )
                if isinstance(error, ProviderError):
                    raise
                raise ProviderError(
                    f"{provider} {entity_type} {provider_id} details normalization failed: {type(error).__name__}: {error}"
                ) from error
            normalized_values = []
            for locale in missing:
                try:
                    payload = payloads.get(locale)
                    if not isinstance(payload, dict):
                        raise ValueError("provider omitted the requested locale")
                    normalized = self._normalize(
                        provider, client, entity_type, provider_id, payload
                    )
                except Exception as error:
                    raise ProviderError(
                        f"{provider} {entity_type} {provider_id} {locale} normalization failed: {type(error).__name__}: {error}"
                    ) from error
                if locale in prior_artists:
                    old = prior_artists[locale]
                    previous = (old.get("providers") or {}).get("musicbrainz") or {}
                    if previous.get("utaitedb"):
                        normalized.setdefault("providers", {}).setdefault(
                            "musicbrainz", {}
                        ).setdefault("utaitedb", previous["utaitedb"])
                normalized_values.append((locale, normalized))
            if batch_cache_writes and normalized_values:
                put_many = getattr(cache_store, "put_many", None)
                if callable(put_many):
                    put_many(
                        [
                            (
                                provider,
                                entity_type,
                                provider_id,
                                locale,
                                normalized,
                            )
                            for locale, normalized in normalized_values
                        ]
                    )
                else:
                    for locale, normalized in normalized_values:
                        cache_store.put(
                            provider, entity_type, provider_id, locale, normalized
                        )
            for locale, normalized in normalized_values:
                if not batch_cache_writes:
                    cache_store.put(
                        provider, entity_type, provider_id, locale, normalized
                    )
                self._scan_cache_put(
                    ("document", provider, entity_type, provider_id, locale),
                    ("ok", copy.deepcopy(normalized)),
                )
                if project:
                    from app.metadata_services import MetadataSearchProjection

                    MetadataSearchProjection(cache_store.db).project(
                        provider,
                        entity_type,
                        provider_id,
                        locale,
                        normalized,
                        target_entity_id=target_entity_id,
                    )
                logger.info(
                    "metadata cached provider=%s entity_type=%s provider_id=%s locale=%s images=%d",
                    provider,
                    entity_type,
                    provider_id,
                    locale,
                    len(normalized.get("images", [])),
                )
                values[locale] = normalized
            return values

    def _cache_normalized(
        self,
        provider: str,
        entity_type: str,
        provider_id: str,
        locale: str,
        client,
        payload: dict,
        target_entity_id: str | None = None,
    ) -> dict:
        normalized = self._normalize(
            provider, client, entity_type, provider_id, payload
        )
        self.cache.put(provider, entity_type, provider_id, locale, normalized)
        from app.metadata_services import MetadataSearchProjection

        MetadataSearchProjection(self.cache.db).project(
            provider,
            entity_type,
            provider_id,
            locale,
            normalized,
            target_entity_id=target_entity_id,
        )
        logger.info(
            "metadata cached provider=%s entity_type=%s provider_id=%s locale=%s images=%d",
            provider,
            entity_type,
            provider_id,
            locale,
            len(normalized.get("images", [])),
        )
        return normalized

    @staticmethod
    def _normalize(provider, client, entity_type, provider_id, payload):
        result = client.normalize(entity_type, provider_id, payload)
        if provider == "musicbrainz" and entity_type == "artist":
            enrich_artist(payload, provider_id, result)
        return result

    def fetch_for_identity(
        self, provider: str, entity_type: str, provider_id: str
    ) -> dict:
        """Fetch an unlocalized identity/hierarchy response without caching metadata."""
        client = self.client(provider)
        return client.normalize(
            entity_type, provider_id, client.details(entity_type, provider_id, "en")
        )

    def series_child_ids(self, provider: str, provider_id: str) -> dict:
        """Fetch provider child identities without caching localized child metadata."""
        if provider != "tvdb":
            return {"seasons": [], "episodes": []}
        hierarchy = self.client(provider).series_hierarchy(provider_id)
        seasons = []
        for value in hierarchy.get("extended", {}).get("data", {}).get("seasons") or []:
            season_number = value.get("seasonNumber")
            if season_number is None:
                season_number = value.get("number")
            if value.get("id") is None or season_number is None:
                continue
            seasons.append(
                {
                    "seasonNumber": int(season_number),
                    "providerId": str(value["id"]),
                }
            )
        episodes = []
        for value in hierarchy.get("episodes", []) or []:
            season_number = value.get("seasonNumber")
            if season_number is None:
                season_number = value.get("season")
            episode_number = value.get("number")
            if episode_number is None:
                episode_number = value.get("episodeNumber")
            if (
                value.get("id") is None
                or season_number is None
                or episode_number is None
            ):
                continue
            episodes.append(
                {
                    "seasonNumber": int(season_number),
                    "episodeNumber": int(episode_number),
                    "providerId": str(value["id"]),
                }
            )
        return {"seasons": seasons, "episodes": episodes}

    def aggregate_series(
        self, provider: str, provider_id: str, locale: str = "en", force: bool = False
    ) -> dict:
        """Cache a resolved series and its season/episode hierarchy in batches."""
        client = self.client(provider)
        records = {"series": None, "seasons": [], "episodes": []}
        if provider == "tvdb":
            hierarchies = getattr(self, "_tvdb_hierarchies", None)
            if hierarchies is None:
                hierarchies = self._tvdb_hierarchies = {}
            hierarchy = hierarchies.get(provider_id)
            if hierarchy is None:
                hierarchy = client.series_hierarchy(provider_id)
                hierarchies[provider_id] = hierarchy
                if len(hierarchies) > self.MAX_TVDB_HIERARCHIES:
                    oldest = next(
                        (key for key in hierarchies if key != provider_id), provider_id
                    )
                    hierarchies.pop(oldest, None)
            # TVDB's hierarchy endpoint has no locale parameter and its
            # extended series record is commonly returned in the catalogue's
            # default language.  Caching that record under every configured
            # locale makes a Japanese title appear in the English cache until
            # a manual metadata refresh runs.  Fetch the series through the
            # locale-aware translation endpoint instead.  Legacy hierarchy
            # rows without the provenance marker are deliberately refreshed
            # once so existing libraries repair themselves on their next
            # series scan.
            cached = self.cache.get(provider, "series", provider_id, locale)
            cache_matches_locale = cached and cached.get("_metadataLocale") == locale
            records["series"] = self.fetch(
                provider,
                "series",
                provider_id,
                locale,
                force=force or not cache_matches_locale,
            )

            seasons = (hierarchy["extended"].get("data") or {}).get("seasons") or []
            for season in seasons:
                season_type = season.get("type")
                if isinstance(season_type, dict):
                    season_type = season_type.get("type")
                if season_type and str(season_type).lower() not in {
                    "official",
                    "aired",
                    "default",
                }:
                    continue
                number = season.get("seasonNumber")
                if number is None:
                    number = season.get("number")
                if season.get("id") is None or number is None:
                    continue
                season_id = str(season["id"])
                # This aggregate is an identity-mapping pass.  Child
                # metadata is fetched once by LibraryScanner._seed_all_children;
                # fetching every season here would duplicate provider work for
                # every configured locale and block the shared database.
                normalized = client.normalize("season", season_id, {"data": season})
                records["seasons"].append(normalized)
            for episode in hierarchy["episodes"]:
                episode_id = episode.get("id")
                season_number = episode.get("seasonNumber")
                if season_number is None:
                    season_number = episode.get("season")
                episode_number = episode.get("number")
                if episode_number is None:
                    episode_number = episode.get("episodeNumber")
                if (
                    episode_id is None
                    or season_number is None
                    or episode_number is None
                ):
                    continue
                normalized = client.normalize(
                    "episode", str(episode_id), {"data": episode}
                )
                records["episodes"].append(normalized)
            return records
        if provider == "tmdb":
            hierarchy = client.series_hierarchy(provider_id, locale)
            records["series"] = self._cache_normalized(
                provider, "series", provider_id, locale, client, hierarchy["series"]
            )
            for value in hierarchy["seasons"]:
                details = value["details"]
                season_number = details.get("season_number")
                if season_number is None:
                    season_number = value["summary"].get("season_number")
                if season_number is None:
                    continue
                season_id = f"{provider_id}:{season_number}"
                records["seasons"].append(
                    self._cache_normalized(
                        provider, "season", season_id, locale, client, details
                    )
                )
                for episode in details.get("episodes", []) or []:
                    episode_number = episode.get("episode_number")
                    if episode_number is None:
                        continue
                    episode_id = f"{provider_id}:{season_number}:{episode_number}"
                    normalized = self._cache_normalized(
                        provider, "episode", episode_id, locale, client, episode
                    )
                    if not normalized.get("title") or not any(
                        image.get("type") == PRIMARY
                        for image in normalized.get("images", [])
                    ):
                        try:
                            normalized = self.fetch(
                                provider, "episode", episode_id, locale, force=True
                            )
                        except ProviderError:
                            if not normalized.get("title"):
                                raise
                    records["episodes"].append(normalized)
            return records
        raise ProviderError(f"Series aggregation is unsupported for {provider}")

    def resolve_inventory_entity(
        self,
        entity_type: str,
        query: str,
        year: str | None = None,
        explicit_ids: list[dict] | None = None,
    ) -> dict:
        """Resolve an inventory entity from its authoritative provider.

        Series and movies must be matched by TVDB and TMDB respectively. The
        selected primary record is then the only source of secondary IDs via
        its external/remote database links; searching secondary providers by
        title can match a different entity with the same name.
        """
        priorities = {
            "series": ["tvdb", "tmdb"],
            "movie": ["tmdb", "tvdb"],
            "artist": ["musicbrainz"],
            "release": ["musicbrainz"],
            "track": ["musicbrainz"],
            "recording": ["musicbrainz"],
        }.get(entity_type, [])
        if not priorities:
            raise ProviderError(
                f"No provider resolution strategy exists for {entity_type}"
            )
        primary_provider = priorities[0]
        explicit_by_provider = {
            value["provider"]: value["id"]
            for value in (explicit_ids or [])
            if value.get("provider") == primary_provider and value.get("id")
        }
        errors: list[str] = []
        normalized: dict | None = None
        try:
            client = self.client(primary_provider)
            provider_id = explicit_by_provider.get(primary_provider)
            if not provider_id:
                candidates = (
                    client.search(entity_type, query, year)
                    if primary_provider == "tmdb"
                    else client.search(entity_type, query)
                )
                provider_id = _select_match(candidates, query, year)
            normalized = self.fetch(
                primary_provider, entity_type, str(provider_id), "en", force=True
            )
            explicit_by_provider[primary_provider] = str(provider_id)
            for value in normalized.get("ids", []) or []:
                provider = value.get("provider")
                if provider in {"tmdb", "tvdb", "imdb"} and value.get("id"):
                    explicit_by_provider.setdefault(provider, str(value["id"]))
        except (ProviderError, ValueError, KeyError) as error:
            errors.append(f"{primary_provider}: {error}")
        if not normalized or primary_provider not in explicit_by_provider:
            detail = "; ".join(errors) or "no matching provider result"
            raise ProviderError(f"Could not resolve {entity_type} '{query}': {detail}")
        return {
            "metadata": normalized,
            "providerIds": [
                {"provider": provider, "id": provider_id}
                for provider, provider_id in explicit_by_provider.items()
            ],
        }


def _normalized_match_text(value: str) -> str:
    value = (
        unicodedata.normalize("NFKD", value or "")
        .encode("ascii", "ignore")
        .decode()
        .lower()
    )
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def _select_match(candidates: list[dict], query: str, year: str | None = None) -> str:
    wanted = _normalized_match_text(query)
    scored = []
    for candidate in candidates:
        title = _normalized_match_text(str(candidate.get("title") or ""))
        if not title:
            continue
        score = (
            100 if title == wanted else 75 if wanted in title or title in wanted else 0
        )
        if (
            year
            and candidate.get("year")
            and str(candidate["year"])[:4] == str(year)[:4]
        ):
            score += 20
        if score:
            scored.append((score, str(candidate["providerId"])))
    scored.sort(reverse=True)
    if (
        not scored
        or scored[0][0] < 95
        or (len(scored) > 1 and scored[0][0] == scored[1][0])
    ):
        raise ProviderError(f"No unique high-confidence match for '{query}'")
    return scored[0][1]


def _music_match_text(value: object) -> str:
    """Normalize MusicBrainz names without discarding non-Latin scripts."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"[^\w]+", " ", text, flags=re.UNICODE).strip()


def _music_candidate_artists(candidate: dict) -> list[str]:
    values = candidate.get("artists") or candidate.get("artistCredits") or []
    names = []
    for value in values:
        if isinstance(value, dict):
            name = value.get("name")
        else:
            name = value
        if name:
            names.append(_music_match_text(name))
    return names


def _select_music_match(
    candidates: list[dict],
    title: str,
    artist: str | None = None,
    year: str | None = None,
) -> str:
    """Select one high-confidence album/recording result.

    MusicBrainz returns a relevance score, but the local title and artist
    context are still required here.  This prevents a popular album with the
    same short title from replacing a playable local album.
    """
    wanted_title = _music_match_text(title)
    wanted_artist = _music_match_text(artist)
    scored: list[tuple[int, str]] = []
    for candidate in candidates:
        provider_id = str(candidate.get("providerId") or "")
        candidate_title = _music_match_text(candidate.get("title"))
        if not provider_id or not wanted_title or not candidate_title:
            continue
        if candidate_title == wanted_title:
            score = 100
        elif wanted_title in candidate_title or candidate_title in wanted_title:
            score = 70
        else:
            continue
        artists = _music_candidate_artists(candidate)
        if wanted_artist:
            if wanted_artist in artists:
                score += 30
            elif any(
                wanted_artist in value or value in wanted_artist for value in artists
            ):
                score += 15
        if (
            year
            and candidate.get("year")
            and str(candidate["year"])[:4] == str(year)[:4]
        ):
            score += 10
        scored.append((score, provider_id))
    scored.sort(reverse=True)
    if (
        not scored
        or scored[0][0] < 100
        or (len(scored) > 1 and scored[0][0] == scored[1][0])
    ):
        raise ProviderError(
            f"No unique high-confidence MusicBrainz match for '{title}'"
        )
    return scored[0][1]


def choose_image(images: list[dict], requested: str, image_type: str) -> dict | None:
    return choose_artwork(images, requested, image_type, None, [])


def _language_family(value: str) -> str:
    """Normalize a language tag to its base code without provider assumptions."""
    return (value or "").lower().split("-", 1)[0].split("_", 1)[0]
