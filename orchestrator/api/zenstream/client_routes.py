from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import time
import uuid
from collections import defaultdict, deque
from contextlib import suppress
from pathlib import Path
from typing import Annotated

from app import deezer_artwork, licensed_artwork, utaite_artwork
from app.account_consolidation_devices import (
    NativeRecoveryRequest,
    NativeStageRequest,
    recover_native_plan,
    submit_native_stage,
)
from app.account_consolidation_review import AccountConsolidationReview
from app.account_consolidation_transfer import AccountConsolidationTransfer
from app.artwork_variants import (
    ArtworkVariantSource,
    cache_for,
    normalize_variant_width,
    source_version,
)
from app.avatar import (
    AVATAR_MAX_BYTES,
    AvatarCrop,
    AvatarError,
    AvatarTooLargeError,
    AvatarUnsupportedError,
    UserAvatarStore,
)
from app.catalog import Catalog
from app.catalog_read_model import CatalogReadModel
from app.client_auth import (
    ARTWORK_TICKET_TTL_SECONDS,
    AUTH_FLOW_HEADER,
    AUTH_FLOW_VERSION,
    CLIENT_SESSION_COOKIE,
    DEV_CLIENT_SESSION_COOKIE,
    DEV_REFRESH_SESSION_COOKIE,
    REFRESH_SESSION_COOKIE,
    account_from_access,
    administrator_origin_allowed,
    bearer_token,
    confirmed_session_revocation,
    cookie_secure,
    issue_ticket,
    refresh_cookie_name,
    refresh_cookie_token,
    require_account,
    require_browser_administrator,
    session_cookie_name,
    session_id_for_token,
    websocket_account,
    websocket_identity,
)
from app.discord_webhooks import publish as publish_discord
from app.foreground import (
    WorkerLaneOverloaded,
    run_auth,
    run_control,
    run_foreground,
    run_hls_wait,
)
from app.images import LocalArtworkCache
from app.intro_outro import IntroOutroStore
from app.language_registry import language_options
from app.local_metadata import local_artwork_type
from app.logging_config import get_logger
from app.lyrics import lyrics_to_vtt
from app.metadata_services import asset_executor
from app.models.account import Account, RefreshTokenError
from app.models.account_preference import AccountPreference
from app.models.metadata import MetadataLanguageSettings
from app.models.playback_viewer import PlaybackViewerStore, normalize_device_metadata
from app.netease_lyrics import (
    LyricsFallback,
    NetEaseUnavailable,
    fetch_netease_lyrics,
    netease_enabled,
)
from app.playback import PlaybackManager, ffmpeg_path
from app.playlists import PlaylistService
from app.trickplay import TrickplayExtractor
from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask

from api.zenstream.library_routes import authenticate_admin_request

router = APIRouter()
catalog = Catalog()
playlists = PlaylistService(catalog)
media = PlaybackManager()
trickplay = TrickplayExtractor()
intro_outro = IntroOutroStore()
logger = get_logger("playback_routes")
AUTH_BODY_LIMIT_BYTES = 16 * 1024
VIEWER_SOCKET_KEEPALIVE_SECONDS = 15
_viewer_control_connections: dict[str, asyncio.Event] = {}
RESOURCE_TICKET_TTL_SECONDS = 15 * 60
CATALOG_SCAN_EVENT_INTERVAL_SECONDS = 5.0
_RATE_LIMIT_EVENTS: dict[tuple[str, str], deque[float]] = defaultdict(deque)
RATE_LIMIT_KEY_RETENTION_SECONDS = 5 * 60
MAX_RATE_LIMIT_KEYS = 10_000
CARD_METADATA_FIELDS = {
    "title",
    "date",
    "year",
    "runtimeMinutes",
    "communityRating",
    "officialRating",
    "tags",
    "genres",
    "albumArtist",
    "albumType",
    "albumSecondaryTypes",
    "artists",
    "contributingArtists",
    "album",
    "albumId",
    "label",
    "tracks",
    "durationSeconds",
    "discNumber",
    "trackNumber",
    "show",
    "releaseDate",
    "images",
}


async def _require_account(request: Request) -> tuple[dict, str]:
    return await run_auth(require_account, request)


async def _require_access(request: Request, kind: str = "resource", **claims):
    return await run_auth(account_from_access, request, kind, **claims)


async def _require_image_access(request: Request):
    try:
        return await _require_access(request)
    except HTTPException as error:
        if error.status_code != 401:
            raise
        return await _require_access(request, "artwork")


def _requested_variant_width(request: Request) -> int | None:
    try:
        width = normalize_variant_width(request.query_params.get("w"))
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return width


async def _artwork_file_response(
    source: ArtworkVariantSource,
    requested_width: int | None,
    requested_version: str | None,
):
    versioned = bool(requested_version)
    if requested_width is None:
        return FileResponse(
            source.path,
            media_type="image/webp",
            headers={
                "Cache-Control": (
                    "private, max-age=31536000, immutable"
                    if versioned
                    else "private, max-age=300"
                )
            },
        )

    db_file = getattr(catalog.db, "db_file", None)
    if not isinstance(db_file, (str, os.PathLike)):
        db_file = None
    cache = cache_for(db_file)
    variant = cache.get(source, requested_width)
    if variant is None:
        future = cache.submit(source, requested_width, asset_executor)
        if future is not None:
            try:
                await asyncio.wait_for(
                    asyncio.shield(asyncio.wrap_future(future)), timeout=0.25
                )
            except asyncio.TimeoutError:
                pass
            except Exception:
                logger.debug(
                    "artwork variant generation failed path=%s width=%s",
                    source.path,
                    requested_width,
                    exc_info=True,
                )
        variant = cache.get(source, requested_width)
    if variant is not None:
        return FileResponse(
            variant,
            media_type="image/webp",
            headers={
                "Cache-Control": (
                    "private, max-age=31536000, immutable"
                    if versioned
                    else "private, max-age=300"
                ),
                "X-ZenStream-Image-Variant": str(requested_width),
            },
        )

    # The original is a safe cold-start fallback. Do not cache it under the
    # variant URL, otherwise a browser could keep the oversized response after
    # the background conversion completes.
    return FileResponse(
        source.path,
        media_type="image/webp",
        headers={
            "Cache-Control": "private, no-store",
            "X-ZenStream-Image-Variant": "original-fallback",
        },
    )


def _save_avatar(
    user_id: str, content: bytes, content_type: str | None, crop: AvatarCrop
):
    return UserAvatarStore().save(user_id, content, content_type, crop)


def _remove_avatar(user_id: str) -> None:
    UserAvatarStore().remove(user_id)


def _resolve_avatar(user_id: str, requested_version: str | None):
    return UserAvatarStore().resolve(user_id, requested_version)


def _avatar_file_response(result, requested_version: str | None):
    if result is None:
        raise HTTPException(404, "Avatar not found.")
    path, _, file_format = result
    return FileResponse(
        path,
        media_type="image/gif" if file_format == "gif" else "image/webp",
        headers={
            "Cache-Control": (
                "private, max-age=31536000, immutable"
                if requested_version
                else "private, no-cache"
            )
        },
    )


def _request_device_metadata(data: dict) -> dict | None:
    value = data.get("device")
    if not isinstance(value, dict):
        value = {
            key: data.get(key)
            for key in (
                "deviceId",
                "deviceType",
                "browser",
                "operatingSystem",
                "deviceName",
                "clientName",
                "clientVersion",
            )
            if data.get(key) is not None
        }
    normalized = normalize_device_metadata(value)
    if not any(
        normalized.get(key)
        for key in (
            "deviceId",
            "browser",
            "operatingSystem",
            "deviceName",
            "clientName",
            "clientVersion",
        )
    ):
        return None
    return normalized


def _authenticate_and_create_session(
    username: str,
    password: str,
    device_metadata: dict | None = None,
    ip_address: str | None = None,
    supports_refresh: bool = False,
):
    return Account().login_session(
        username,
        password,
        device_metadata=device_metadata,
        ip_address=ip_address if device_metadata is not None else None,
        supports_refresh=supports_refresh,
    )


def _supports_refresh_flow(data: dict) -> bool:
    return data.get("authFlow") == AUTH_FLOW_VERSION


def _heartbeat_playback_viewer(
    user_id: str,
    auth_session_id: str,
    viewer_id: str,
    payload: dict,
    ip_address: str | None = None,
    *,
    socket_control: bool = False,
):
    return PlaybackViewerStore().heartbeat(
        user_id,
        auth_session_id,
        viewer_id,
        payload,
        ip_address,
        socket_control=socket_control,
    )


def _end_playback_viewer_sync(user_id: str, auth_session_id: str, viewer_id: str):
    return PlaybackViewerStore().end_viewer(user_id, auth_session_id, viewer_id)


def _direct_path_and_metadata(user_id: str, entity_id: str, source_id: str | None):
    return media.direct_path_and_metadata(user_id, entity_id, source_id)


def _read_playlist(path: Path, access: str) -> str:
    lines = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        lines.append(
            f"{line}{'&' if '?' in line else '?'}access={access}"
            if line and not line.startswith("#")
            else line
        )
    return "\n".join(lines) + "\n"


def _catalog_item(value: object) -> bool:
    return bool(
        isinstance(value, dict)
        and isinstance(value.get("id"), str)
        and isinstance(value.get("metadata"), dict)
        and "userState" in value
    )


def _card_item(value: dict) -> dict:
    result = dict(value)
    source_metadata = value.get("metadata")
    metadata = {
        key: field
        for key, field in source_metadata.items()
        if key in CARD_METADATA_FIELDS
    }
    images = metadata.get("images")
    if isinstance(images, dict):
        metadata["images"] = {
            image_type: image
            for image_type in ("Primary", "Backdrop")
            if isinstance((image := images.get(image_type)), dict)
        }
    result["metadata"] = metadata
    return result


def _catalog_response(value, view: str | None, limit: int | None = None):
    if view not in {None, "full", "card"}:
        raise HTTPException(400, "Unsupported catalog view.")
    if view != "card" and limit is None:
        return value

    def transform(current, *, stack_episode_items: bool = False):
        if _catalog_item(current):
            return _card_item(current) if view == "card" else current
        if isinstance(current, list):
            items = current
            if (
                limit is not None
                and items
                and all(_catalog_item(item) for item in items)
            ):
                items = (
                    _limit_stacked_catalog_items(items, limit)
                    if stack_episode_items
                    else items[:limit]
                )
            return [transform(item) for item in items]
        if isinstance(current, dict):
            stacked_row = current.get("stackEpisodes") is True
            return {
                key: transform(
                    item,
                    stack_episode_items=stacked_row and key == "items",
                )
                for key, item in current.items()
            }
        return current

    return transform(value)


def _limit_stacked_catalog_items(items: list[dict], limit: int) -> list[dict]:
    """Preserve every episode in the first `limit` series stacks."""
    selected = []
    series_ids: set[str] = set()
    for item in items:
        series_id = item.get("seriesId")
        group_id = (
            f"series:{series_id}"
            if isinstance(series_id, str) and series_id
            else f"item:{item['id']}"
        )
        if group_id not in series_ids:
            if len(series_ids) >= limit:
                continue
            series_ids.add(group_id)
        selected.append(item)
    return selected


def _client_address(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    trusted = {
        value.strip()
        for value in os.getenv("TRUSTED_PROXY_IPS", "").split(",")
        if value.strip()
    }
    if peer in trusted:
        forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
        if forwarded:
            return forwarded
    return peer


def _enforce_rate_limit(
    request: Request, bucket: str, limit: int, window: int = 60
) -> None:
    now = time.monotonic()
    if len(_RATE_LIMIT_EVENTS) >= MAX_RATE_LIMIT_KEYS:
        prune_rate_limit_events(now)
    key = (bucket, _client_address(request))
    events = _RATE_LIMIT_EVENTS[key]
    while events and now - events[0] >= window:
        events.popleft()
    if len(events) >= limit:
        retry_after = max(1, int(window - (now - events[0])))
        raise HTTPException(
            429,
            "Too many requests. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )
    events.append(now)
    if len(_RATE_LIMIT_EVENTS) > MAX_RATE_LIMIT_KEYS:
        prune_rate_limit_events(now)


def prune_rate_limit_events(now: float | None = None) -> int:
    """Drop idle rate-limit buckets and enforce a hard key ceiling."""
    current = time.monotonic() if now is None else now
    cutoff = current - RATE_LIMIT_KEY_RETENTION_SECONDS
    stale = [
        key
        for key, events in _RATE_LIMIT_EVENTS.items()
        if not events or events[-1] < cutoff
    ]
    for key in stale:
        _RATE_LIMIT_EVENTS.pop(key, None)
    if len(_RATE_LIMIT_EVENTS) > MAX_RATE_LIMIT_KEYS:
        oldest = sorted(
            _RATE_LIMIT_EVENTS,
            key=lambda key: (
                _RATE_LIMIT_EVENTS[key][-1]
                if _RATE_LIMIT_EVENTS[key]
                else float("-inf")
            ),
        )
        for key in oldest[: len(_RATE_LIMIT_EVENTS) - MAX_RATE_LIMIT_KEYS]:
            _RATE_LIMIT_EVENTS.pop(key, None)
    return len(stale)


async def _bounded_json_object(
    request: Request,
    limit: int = AUTH_BODY_LIMIT_BYTES,
    allow_empty: bool = False,
) -> dict:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            length = int(content_length)
            if length < 0:
                raise ValueError
            if length > limit:
                raise HTTPException(413, "Request body is too large.")
        except ValueError as error:
            raise HTTPException(400, "Invalid Content-Length header.") from error
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413, "Request body is too large.")
    if allow_empty and not body.strip():
        return {}
    try:
        value = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise HTTPException(400, "A JSON object is required.") from error
    if not isinstance(value, dict):
        raise HTTPException(400, "A JSON object is required.")
    return value


def _clear_browser_refresh_cookies(response: Response, request: Request) -> None:
    refresh_primary = refresh_cookie_name(request)
    response.delete_cookie(
        refresh_primary,
        secure=cookie_secure(request),
        httponly=True,
        samesite="strict",
        path="/",
    )
    if refresh_primary != REFRESH_SESSION_COOKIE:
        response.delete_cookie(
            REFRESH_SESSION_COOKIE,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
    if refresh_primary != DEV_REFRESH_SESSION_COOKIE:
        response.delete_cookie(
            DEV_REFRESH_SESSION_COOKIE,
            secure=False,
            httponly=True,
            samesite="strict",
            path="/",
        )


def _clear_browser_session_cookies(response: Response, request: Request) -> None:
    primary_cookie = session_cookie_name(request)
    response.delete_cookie(
        primary_cookie,
        secure=cookie_secure(request),
        httponly=True,
        samesite="strict",
        path="/",
    )
    if primary_cookie != CLIENT_SESSION_COOKIE:
        response.delete_cookie(
            CLIENT_SESSION_COOKIE,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
    if primary_cookie != DEV_CLIENT_SESSION_COOKIE:
        response.delete_cookie(
            DEV_CLIENT_SESSION_COOKIE,
            secure=False,
            httponly=True,
            samesite="strict",
            path="/",
        )
    _clear_browser_refresh_cookies(response, request)


def _set_browser_session_cookies(
    response: Response, request: Request, session: dict
) -> None:
    access_max_age = max(1, int(session.get("expiresIn") or 7 * 24 * 60 * 60))
    response.set_cookie(
        session_cookie_name(request),
        session["token"],
        max_age=access_max_age,
        secure=cookie_secure(request),
        httponly=True,
        samesite="strict",
        path="/",
    )
    refresh_token = session.get("refreshToken")
    if refresh_token:
        response.set_cookie(
            refresh_cookie_name(request),
            refresh_token,
            max_age=max(1, int(session.get("refreshExpiresIn") or 30 * 24 * 60 * 60)),
            secure=cookie_secure(request),
            httponly=True,
            samesite="strict",
            path="/",
        )
    else:
        _clear_browser_session_cookies(response, request)
        response.set_cookie(
            session_cookie_name(request),
            session["token"],
            max_age=access_max_age,
            secure=cookie_secure(request),
            httponly=True,
            samesite="strict",
            path="/",
        )


async def _bounded_binary_body(
    request: Request, limit: int = AVATAR_MAX_BYTES
) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            length = int(content_length)
            if length < 0:
                raise ValueError
            if length > limit:
                raise HTTPException(413, "Avatar file is too large.")
        except ValueError as error:
            raise HTTPException(400, "Invalid Content-Length header.") from error
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413, "Avatar file is too large.")
    if not body:
        raise HTTPException(400, "Avatar file is empty.")
    return bytes(body)


def _catalog_status_payload(user_id: str) -> dict:
    status = CatalogReadModel(catalog.db).status()
    allowed = catalog.allowed_libraries(user_id)
    has_library_summary = bool(
        catalog.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_library_summary'"
        )
    )
    libraries = (
        catalog.db.execute(
            (
                f"SELECT l.id,l.scan_state,l.last_scan_finished_at,COALESCE(p.generation,0),p.last_root_entity_id "
                f"FROM libraries l LEFT JOIN catalog_library_summary p ON p.library_id=l.id "
                f"WHERE l.id IN ({','.join('?' for _ in allowed)}) ORDER BY l.id"
                if has_library_summary
                else f"SELECT id,scan_state,last_scan_finished_at,0,NULL FROM libraries WHERE id IN ({','.join('?' for _ in allowed)}) ORDER BY id"
            ),
            sorted(allowed),
        )
        if allowed
        else []
    )
    return {
        "generation": int(status[1] or 0) if status else 0,
        "state": status[0] if status else "unavailable",
        "updatedAt": status[2] if status else None,
        "libraries": [
            {
                "id": row[0],
                "scanState": row[1],
                "lastScanFinishedAt": row[2],
                "catalogGeneration": int(row[3]),
                "lastRootEntityId": row[4],
            }
            for row in libraries
        ],
    }


def _catalog_status_fingerprint(payload: dict) -> tuple:
    return (
        payload["generation"],
        payload["state"],
        tuple(
            (
                value["id"],
                value["scanState"],
                value["lastScanFinishedAt"],
                value["catalogGeneration"],
                value["lastRootEntityId"],
            )
            for value in payload["libraries"]
        ),
    )


def _catalog_update_event(
    previous_libraries: dict[str, tuple],
    library: dict,
    current_time: float,
    last_scan_sent: dict[str, float],
) -> dict | None:
    current_value = (
        library["id"],
        library["scanState"],
        library["lastScanFinishedAt"],
        library["catalogGeneration"],
        library["lastRootEntityId"],
    )
    if previous_libraries.get(library["id"]) == current_value:
        return None

    scanning = library["scanState"] == "scanning"
    if scanning:
        previous_time = last_scan_sent.get(library["id"])
        if (
            previous_time is not None
            and current_time - previous_time < CATALOG_SCAN_EVENT_INTERVAL_SECONDS
        ):
            return None
        last_scan_sent[library["id"]] = current_time
    else:
        # A ready/error/idle transition is the terminal refresh signal for
        # the scan, regardless of when the last progress event was sent.
        last_scan_sent.pop(library["id"], None)

    return {
        "type": "catalog.updated",
        "libraryId": library["id"],
        "rootEntityId": library["lastRootEntityId"],
        "generation": library["catalogGeneration"],
        "reason": "scan" if scanning else "refresh",
    }


@router.post("/api/auth/login")
async def login(request: Request):
    _enforce_rate_limit(request, "login", 10)
    data = await _bounded_json_object(request)
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    authenticated = await run_auth(
        _authenticate_and_create_session,
        username,
        password,
        _request_device_metadata(data),
        _client_address(request),
        _supports_refresh_flow(data),
    )

    if not authenticated:
        raise HTTPException(401, "Invalid credentials.")
    account, session = authenticated
    await run_control(
        publish_discord, "user.login", user=account["id"], client="ZenStream app"
    )
    return {**session, "user": account}


@router.get("/api/auth/me")
async def me(request: Request):
    try:
        account, _ = await _require_account(request)
    except HTTPException as error:
        if error.status_code == 401:
            revocation = await run_auth(confirmed_session_revocation, request)
            if revocation is not None:
                raise HTTPException(
                    401, revocation, headers={"Cache-Control": "no-store"}
                ) from error
        raise
    permissions = await run_auth(Account().subtitle_permissions, account["id"])
    return {"user": {**account, "subtitlePermissions": permissions}}


@router.get("/api/account/consolidation-preparations")
async def list_consolidation_preparations(request: Request):
    account, token = await _require_account(request)
    try:
        result = await run_control(
            Account().list_consolidation_preparations, account["id"], token
        )
    except PermissionError as error:
        raise HTTPException(401, "Authentication required.") from error
    except ValueError as error:
        raise HTTPException(503, "Server identity is unavailable.") from error
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/api/account/consolidation-preparations/{operation_id}/observe")
async def observe_consolidation_preparation(operation_id: str, request: Request):
    if not bearer_token(
        request.headers.get("authorization")
    ) and not administrator_origin_allowed(request):
        raise HTTPException(403, "Cross-site request rejected.")
    account, token = await _require_account(request)
    data = await _bounded_json_object(request)
    try:
        result = await run_control(
            Account().observe_consolidation_preparation,
            account["id"],
            token,
            operation_id,
            data.get("version"),
        )
    except PermissionError as error:
        raise HTTPException(401, "Authentication required.") from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except KeyError as error:
        raise HTTPException(404, "Preparation not found.") from error
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/api/account/consolidation-preparations/{operation_id}/receipt")
async def recover_consolidation_receipt(operation_id: str, request: Request):
    account, token = await _require_account(request)
    headers = {"Cache-Control": "no-store"}
    try:
        receipt = await run_control(
            AccountConsolidationTransfer.recover,
            Account(),
            operation_id,
            account["id"],
            token,
        )
    except PermissionError as error:
        raise HTTPException(401, "Authentication required.", headers=headers) from error
    except KeyError as error:
        raise HTTPException(
            404, "Transfer receipt not found.", headers=headers
        ) from error
    return JSONResponse(receipt, headers=headers)


async def _require_consolidation_writer(request: Request):
    if not bearer_token(
        request.headers.get("authorization")
    ) and not administrator_origin_allowed(request):
        raise HTTPException(403, "Cross-site request rejected.")
    return await _require_account(request)


async def _run_consolidation_write(executor, action, *args):
    headers = {"Cache-Control": "no-store"}
    try:
        result = await executor(action, *args)
    except KeyError as error:
        raise HTTPException(
            404, "Account transfer not found.", headers=headers
        ) from error
    except PermissionError as error:
        raise HTTPException(403, str(error), headers=headers) from error
    except ValueError as error:
        raise HTTPException(409, str(error), headers=headers) from error
    return JSONResponse(
        result if result is not None else {"approved": True}, headers=headers
    )


@router.post("/api/account/consolidation-preparations/{operation_id}/review")
async def review_consolidation(operation_id: str, request: Request):
    account, token = await _require_consolidation_writer(request)
    return await _run_consolidation_write(
        run_control,
        AccountConsolidationReview(Account()).review,
        operation_id,
        account["id"],
        token,
    )


@router.post("/api/account/consolidation-preparations/{operation_id}/stage")
async def stage_consolidation_device(operation_id: str, request: Request):
    account, token = await _require_consolidation_writer(request)
    data = await _bounded_json_object(request, limit=262144)
    try:
        stage = NativeStageRequest.model_validate(data)
    except ValidationError as error:
        raise HTTPException(422, "Invalid native transfer stage.") from error
    return await _run_consolidation_write(
        run_control,
        submit_native_stage,
        Account(),
        account["id"],
        token,
        operation_id,
        stage,
    )


@router.post("/api/account/consolidation-preparations/{operation_id}/recover-device")
async def recover_consolidation_device(operation_id: str, request: Request):
    account, token = await _require_consolidation_writer(request)
    data = await _bounded_json_object(request)
    try:
        proof = NativeRecoveryRequest.model_validate(data)
    except ValidationError as error:
        raise HTTPException(422, "Invalid native transfer recovery request.") from error
    return await _run_consolidation_write(
        run_control,
        recover_native_plan,
        Account(),
        account["id"],
        token,
        operation_id,
        proof,
    )


@router.post("/api/account/consolidation-preparations/{operation_id}/approve")
async def approve_consolidation(operation_id: str, request: Request):
    account, token = await _require_consolidation_writer(request)
    _enforce_rate_limit(request, "consolidation-reauthentication", 15)
    data = await _bounded_json_object(request)
    review_id, password = data.get("reviewId"), data.get("currentPassword")
    if (
        not isinstance(review_id, str)
        or not review_id
        or not isinstance(password, str)
        or not password
    ):
        raise HTTPException(400, "Enter a review ID and the current password.")
    return await _run_consolidation_write(
        run_auth,
        AccountConsolidationReview(Account()).approve,
        operation_id,
        review_id,
        account["id"],
        token,
        password,
    )


@router.post("/api/account/consolidation-preparations/{operation_id}/commit")
async def commit_consolidation(operation_id: str, request: Request):
    account, token = await _require_consolidation_writer(request)
    data = await _bounded_json_object(request)
    review_id = data.get("reviewId")
    if not isinstance(review_id, str) or not review_id:
        raise HTTPException(400, "Enter the approved review ID.")
    return await _run_consolidation_write(
        run_control,
        AccountConsolidationTransfer(AccountConsolidationReview(Account())).commit,
        operation_id,
        review_id,
        account["id"],
        token,
        True,
    )


@router.post("/api/account/avatar")
async def upload_avatar(
    request: Request,
    crop_x: float = Query(..., alias="cropX"),
    crop_y: float = Query(..., alias="cropY"),
    crop_size: float = Query(..., alias="cropSize"),
    rotation: int = Query(...),
):
    account, _ = await _require_account(request)
    content = await _bounded_binary_body(request)
    try:
        version = await run_control(
            _save_avatar,
            account["id"],
            content,
            request.headers.get("content-type"),
            AvatarCrop(crop_x, crop_y, crop_size, rotation),
        )
    except AvatarTooLargeError as error:
        raise HTTPException(413, str(error)) from error
    except AvatarUnsupportedError as error:
        raise HTTPException(415, str(error)) from error
    except AvatarError as error:
        raise HTTPException(422, str(error)) from error
    return {"avatarVersion": version}


@router.delete("/api/account/avatar")
async def delete_avatar(request: Request):
    account, _ = await _require_account(request)
    await run_control(_remove_avatar, account["id"])
    return {"avatarVersion": None}


@router.post("/api/account/password", status_code=204)
async def change_password(request: Request):
    account, _ = await _require_account(request)
    data = await _bounded_json_object(request)
    try:
        await run_auth(
            Account().change_password,
            account["id"],
            str(data.get("currentPassword") or ""),
            str(data.get("newPassword") or ""),
            str(data.get("confirmNewPassword") or ""),
        )
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error

    response = Response(status_code=204)
    _clear_browser_session_cookies(response, request)
    return response


@router.get("/api/users/{user_id}/avatar")
async def user_avatar(user_id: str, request: Request):
    await _require_access(request)
    requested_version = request.query_params.get("v") or None
    result = await run_control(_resolve_avatar, user_id, requested_version)
    return _avatar_file_response(result, requested_version)


@router.get("/api/auth/bootstrap")
async def auth_bootstrap(request: Request):
    """Return the authenticated session's small, parallel-startup payload.

    This is additive to ``/auth/me`` and deliberately keeps the ticket optional:
    catalog JSON can render before artwork authorization is available.
    """
    account, token = await _require_account(request)
    upgraded_session = None
    if request.headers.get(AUTH_FLOW_HEADER) == AUTH_FLOW_VERSION:
        upgraded_session = await run_auth(
            Account().upgrade_legacy_session,
            token,
            None,
            _client_address(request),
        )
        if upgraded_session:
            account = upgraded_session["user"]
            token = upgraded_session["token"]
            session_id = upgraded_session["sessionId"]
        else:
            session_id = await run_auth(session_id_for_token, token)
    else:
        session_id = await run_auth(session_id_for_token, token)
    if not session_id:
        raise HTTPException(401, "Authentication required.")
    preference = AccountPreference(account["id"])
    locale, metadata_language, languages = await asyncio.gather(
        run_control(preference.locale),
        run_control(preference.metadata_language),
        run_control(MetadataLanguageSettings().get),
    )
    payload = {
        "user": account,
        "resourceTicket": issue_ticket(
            account["id"],
            "resource",
            RESOURCE_TICKET_TTL_SECONDS,
            sessionId=session_id,
        ),
        "resourceTicketExpiresIn": RESOURCE_TICKET_TTL_SECONDS,
        "artworkTicket": issue_ticket(
            account["id"],
            "artwork",
            ARTWORK_TICKET_TTL_SECONDS,
            sessionId=session_id,
        ),
        "artworkTicketExpiresIn": ARTWORK_TICKET_TTL_SECONDS,
        "locale": locale,
        "metadataLanguage": metadata_language,
        "languages": languages,
        "languageOptions": language_options(locale),
    }
    if not bearer_token(request.headers.get("authorization")):
        role = await run_auth(Account().role_for_user, account["id"])
        payload["canAdminister"] = role in {"admin", "root"}
    if upgraded_session:
        if bearer_token(request.headers.get("authorization")):
            payload.update(
                {
                    "token": upgraded_session["token"],
                    "expiresAt": upgraded_session["expiresAt"],
                    "expiresIn": upgraded_session["expiresIn"],
                    "refreshToken": upgraded_session["refreshToken"],
                    "refreshExpiresAt": upgraded_session["refreshExpiresAt"],
                    "refreshExpiresIn": upgraded_session["refreshExpiresIn"],
                    "sessionId": upgraded_session["sessionId"],
                }
            )
            return payload
        response = JSONResponse(payload)
        _set_browser_session_cookies(response, request, upgraded_session)
        return response
    return payload


@router.put("/api/auth/device", status_code=204)
async def update_auth_device(request: Request):
    """Refresh display metadata for the authenticated session's existing device."""
    account, token = await _require_account(request)
    session_id = await run_auth(session_id_for_token, token)
    if not session_id:
        raise HTTPException(401, "Authentication required.")
    device = _request_device_metadata(await _bounded_json_object(request))
    if not device or not device.get("deviceId"):
        raise HTTPException(400, "Device ID is required.")
    await run_control(
        PlaybackViewerStore().update_session_device,
        account["id"],
        session_id,
        device,
        _client_address(request),
    )
    return Response(status_code=204)


@router.post("/api/auth/browser-login")
async def browser_login(request: Request):
    """Same-site browser login with an HttpOnly bearer cookie."""
    _enforce_rate_limit(request, "login", 10)
    data = await _bounded_json_object(request)
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    device = _request_device_metadata(data)
    authenticated = await run_auth(
        _authenticate_and_create_session,
        username,
        password,
        device,
        _client_address(request),
        _supports_refresh_flow(data),
    )
    if not authenticated:
        raise HTTPException(401, "Invalid credentials.")
    account, session = authenticated
    client = (
        "Desktop" if (device or {}).get("clientName") == "ZenStream Desktop" else "Web"
    )
    await run_control(publish_discord, "user.login", user=account["id"], client=client)
    response = JSONResponse({"user": account}, status_code=200)
    _set_browser_session_cookies(response, request, session)
    return response


@router.post("/api/auth/refresh")
async def refresh(request: Request):
    _enforce_rate_limit(request, "refresh", 60)
    data = await _bounded_json_object(request, allow_empty=True)
    supplied_cookie = refresh_cookie_token(request)
    refresh_token = str(data.get("refreshToken") or supplied_cookie or "")
    if not refresh_token:
        raise HTTPException(401, "Authentication required.")
    refresh_attempt_id = data.get("refreshAttemptId")
    if refresh_attempt_id is not None:
        if not isinstance(refresh_attempt_id, str):
            raise HTTPException(400, "Refresh attempt ID must be a UUID.")
        try:
            refresh_attempt_id = str(uuid.UUID(refresh_attempt_id))
        except ValueError as error:
            raise HTTPException(400, "Refresh attempt ID must be a UUID.") from error
    started_at = time.monotonic()
    flow = "cookie" if supplied_cookie else "bearer"
    host = (
        "".join(
            character
            for character in (request.url.hostname or "unknown").lower()
            if character.isalnum() or character in ".-:[]"
        )[:120]
        or "unknown"
    )
    logger.info(
        "auth refresh started host=%s flow=%s attempt_id=%s",
        host,
        flow,
        refresh_attempt_id or "legacy",
    )
    try:
        session = await run_auth(
            Account().refresh_session,
            refresh_token,
            _request_device_metadata(data),
            _client_address(request),
            refresh_attempt_id,
        )
    except RefreshTokenError as error:
        logger.info(
            "auth refresh completed host=%s flow=%s attempt_id=%s outcome=rejected status=401 duration_ms=%d",
            host,
            flow,
            refresh_attempt_id or "legacy",
            int((time.monotonic() - started_at) * 1000),
        )
        raise HTTPException(401, str(error)) from error
    except Exception as error:
        status_code = getattr(error, "status_code", 500)
        if not isinstance(status_code, int):
            status_code = 500
        logger.warning(
            "auth refresh completed host=%s flow=%s attempt_id=%s outcome=error status=%d error_type=%s duration_ms=%d",
            host,
            flow,
            refresh_attempt_id or "legacy",
            status_code,
            type(error).__name__,
            int((time.monotonic() - started_at) * 1000),
        )
        raise
    logger.info(
        "auth refresh completed host=%s flow=%s attempt_id=%s outcome=success status=200 duration_ms=%d",
        host,
        flow,
        refresh_attempt_id or "legacy",
        int((time.monotonic() - started_at) * 1000),
    )
    if supplied_cookie:
        payload = {
            "user": session["user"],
            "expiresAt": session.get("expiresAt"),
            "expiresIn": session.get("expiresIn"),
        }
    else:
        payload = {key: value for key, value in session.items() if key != "user"}
        payload["user"] = session["user"]
    response = JSONResponse(payload, status_code=200)
    if supplied_cookie:
        _set_browser_session_cookies(response, request, session)
    return response


@router.post("/api/auth/logout", status_code=204)
async def logout(request: Request):
    account, token = await _require_account(request)
    await run_control(Account().revoke, token)
    await run_control(publish_discord, "user.logout", user=account["id"])
    response = Response(status_code=204)
    _clear_browser_session_cookies(response, request)
    return response


@router.get("/api/auth/resource-ticket")
async def resource_ticket(request: Request):
    account, token = await _require_account(request)
    session_id = await run_auth(session_id_for_token, token)
    if not session_id:
        raise HTTPException(401, "Authentication required.")
    return {
        "ticket": issue_ticket(
            account["id"],
            "resource",
            RESOURCE_TICKET_TTL_SECONDS,
            sessionId=session_id,
        ),
        "expiresIn": RESOURCE_TICKET_TTL_SECONDS,
    }


@router.get("/api/auth/artwork-ticket")
async def artwork_ticket(request: Request):
    account, token = await _require_account(request)
    session_id = await run_auth(session_id_for_token, token)
    if not session_id:
        raise HTTPException(401, "Authentication required.")
    return {
        "ticket": issue_ticket(
            account["id"],
            "artwork",
            ARTWORK_TICKET_TTL_SECONDS,
            sessionId=session_id,
        ),
        "expiresIn": ARTWORK_TICKET_TTL_SECONDS,
    }


@router.post("/api/auth/socket-ticket")
async def socket_ticket(request: Request):
    account, token = await _require_account(request)
    session_id = await run_auth(session_id_for_token, token)
    if not session_id:
        raise HTTPException(401, "Authentication required.")
    return {
        "ticket": issue_ticket(account["id"], "socket", 60, sessionId=session_id),
        "expiresIn": 60,
    }


@router.get("/api/catalog/status")
async def catalog_status(request: Request):
    account, _ = await _require_account(request)
    return await run_foreground(_catalog_status_payload, account["id"])


@router.websocket("/api/ws/catalog")
async def catalog_socket(websocket: WebSocket):
    account = await run_auth(websocket_account, websocket)
    if not account:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    previous = None
    last_sent = 0.0
    last_scan_sent: dict[str, float] = {}
    try:
        while True:
            payload = await run_foreground(_catalog_status_payload, account["id"])
            fingerprint = _catalog_status_fingerprint(payload)
            current = asyncio.get_running_loop().time()
            changed = fingerprint != previous
            if changed or current - last_sent >= 15:
                if previous is not None and changed:
                    previous_libraries = {value[0]: value for value in previous[2]}
                    for library in payload["libraries"]:
                        event = _catalog_update_event(
                            previous_libraries,
                            library,
                            current,
                            last_scan_sent,
                        )
                        if event is None:
                            continue
                        await websocket.send_json(event)
                else:
                    await websocket.send_json({"type": "catalog.status", **payload})
                previous = fingerprint
                last_sent = current
            # Notice browser shutdown between status updates. Sending only
            # every 15 seconds otherwise leaves stale tasks blocking restart.
            try:
                async with asyncio.timeout(2):
                    while True:
                        if (await websocket.receive())[
                            "type"
                        ] == "websocket.disconnect":
                            return
            except TimeoutError:
                pass
    except (WebSocketDisconnect, RuntimeError):
        return


@router.get("/api/metadata/languages")
async def metadata_languages(request: Request):
    await _require_account(request)
    return {"languages": await run_control(MetadataLanguageSettings().get)}


@router.get("/api/languages")
async def supported_languages(
    request: Request,
    display_language: str | None = Query(None, alias="displayLanguage"),
):
    account, _ = await _require_account(request)
    if not display_language:
        display_language = await run_control(AccountPreference(account["id"]).locale)
    return {"languages": language_options(display_language)}


@router.get("/api/preferences/locale")
async def get_locale(request: Request):
    account, _ = await _require_account(request)
    return {"locale": await run_control(AccountPreference(account["id"]).locale)}


@router.patch("/api/preferences/locale")
async def set_locale(request: Request):
    account, _ = await _require_account(request)
    try:
        return {
            "locale": await run_control(
                AccountPreference(account["id"]).set_locale,
                (await _bounded_json_object(request)).get("locale"),
            )
        }
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/preferences/metadata-language")
async def get_metadata_language(request: Request):
    account, _ = await _require_account(request)
    return await run_control(AccountPreference(account["id"]).metadata_language)


@router.patch("/api/preferences/metadata-language")
async def set_metadata_language(request: Request):
    account, _ = await _require_account(request)
    try:
        return await run_control(
            AccountPreference(account["id"]).set_metadata_language,
            (await _bounded_json_object(request)).get("language"),
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/preferences/playback")
async def get_playback_preferences(request: Request):
    account, _ = await _require_account(request)
    return await run_control(AccountPreference(account["id"]).playback)


@router.patch("/api/preferences/playback")
async def set_playback_preferences(request: Request):
    account, _ = await _require_account(request)
    try:
        value = await _bounded_json_object(request)
        return await run_control(
            AccountPreference(account["id"]).set_playback,
            value,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/preferences/watch-history")
async def get_watch_history(request: Request):
    account, _ = await _require_account(request)
    return await run_control(AccountPreference(account["id"]).watch_history)


@router.patch("/api/preferences/watch-history")
async def set_watch_history(request: Request):
    account, _ = await _require_account(request)
    try:
        return await run_control(
            AccountPreference(account["id"]).set_watch_history,
            (await _bounded_json_object(request)).get("enabled"),
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/catalog/libraries")
async def libraries(
    request: Request,
    language: str | None = Query(None),
    includeFirstPage: bool = Query(False),
    page: int = Query(1, ge=1),
    pageSize: int = Query(40, ge=1, le=100),
    sortBy: str | None = Query(None),
    sortOrder: str = Query("ascending"),
):
    account, _ = await _require_account(request)
    libraries_value = await run_foreground(catalog.libraries, account["id"])
    if not includeFirstPage:
        return {"libraries": libraries_value}
    preferred = await run_foreground(_preferred, account, language)
    first_pages = await asyncio.gather(
        *(
            run_foreground(
                catalog.list_items,
                account["id"],
                library["id"],
                preferred,
                page=page,
                page_size=pageSize,
                sort_by=sortBy,
                sort_order=sortOrder,
            )
            for library in libraries_value
        )
    )
    return {"libraries": libraries_value, "initialPage": first_pages}


@router.get("/api/catalog/home")
async def home(
    request: Request,
    language: str | None = Query(None),
    section: str | None = Query(None),
    libraryId: str | None = Query(None),
    view: str | None = Query(None),
    limit: int | None = Query(None, ge=1, le=100),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    if section is None:
        result = await run_foreground(catalog.home, account["id"], preferred)
        return _catalog_response(result, view, limit)
    if section == "featured":
        return _catalog_response(
            {
                "latestItems": await run_foreground(
                    catalog.home_featured, account["id"], preferred, limit=limit
                )
            },
            view,
        )
    if section == "continueWatching":
        return _catalog_response(
            {
                "continueWatching": await run_foreground(
                    catalog.home_continue_watching, account["id"], preferred
                )
            },
            view,
            limit,
        )
    if section == "nextUp":
        return _catalog_response(
            {
                "nextUp": await run_foreground(
                    catalog.home_next_up, account["id"], preferred
                )
            },
            view,
            limit,
        )
    if section == "recommendations":
        return _catalog_response(
            {
                "recommendations": await run_foreground(
                    catalog.home_recommendations, account["id"], preferred
                )
            },
            view,
            limit,
        )
    if section == "derived":
        result = await run_foreground(catalog.home_derived, account["id"], preferred)
        return _catalog_response(result, view, limit)
    if section == "library":
        if not libraryId:
            raise HTTPException(
                400, "libraryId is required for the library Home section."
            )
        rows = await run_foreground(
            catalog.home_library_rows, account["id"], preferred, libraryId
        )
        if rows is None:
            raise HTTPException(404, "Library not found.")
        return _catalog_response({"libraryRows": rows}, view, limit)
    raise HTTPException(400, "Unsupported home section.")


def _preferred(account: dict, supplied: str | None) -> str:
    return supplied or AccountPreference(account["id"]).metadata_language()["language"]


@router.get("/api/catalog/items")
async def items(
    request: Request,
    libraryId: str = Query(...),
    language: str | None = Query(None),
    parentId: str | None = Query(None),
    genre: list[str] = Query(default=[]),
    officialRating: list[str] = Query(default=[]),
    yearFrom: int | None = Query(None),
    yearTo: int | None = Query(None),
    watchState: str | None = Query(None),
    favoritesOnly: bool = Query(False),
    artist: list[str] = Query(default=[]),
    albumArtist: list[str] = Query(default=[]),
    albumType: list[str] = Query(default=[]),
    includeFilterOptions: bool = Query(False),
    page: int = Query(1, ge=1),
    pageSize: int = Query(40, ge=1, le=100),
    sortBy: str | None = Query(None),
    sortOrder: str = Query("ascending"),
    view: str | None = Query(None),
    limit: int | None = Query(None, ge=1, le=100),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    effective_page_size = min(pageSize, limit) if limit is not None else pageSize
    result = await run_foreground(
        catalog.list_items,
        account["id"],
        libraryId,
        preferred,
        parent_id=parentId,
        page=page,
        page_size=effective_page_size,
        sort_by=sortBy,
        sort_order=sortOrder,
        genres=genre,
        official_ratings=officialRating,
        year_from=yearFrom,
        year_to=yearTo,
        watch_state=watchState,
        favorites_only=favoritesOnly,
        artists=artist,
        album_artists=albumArtist,
        album_types=albumType,
    )
    if includeFilterOptions:
        result["filterOptions"] = await run_foreground(
            catalog.library_filter_options,
            account["id"],
            preferred,
            libraryId,
        )
    return _catalog_response(result, view)


@router.get("/api/catalog/music/albums")
async def music_albums(
    request: Request,
    libraryId: str | None = Query(None),
    language: str | None = Query(None),
    genre: list[str] = Query(default=[]),
    officialRating: list[str] = Query(default=[]),
    yearFrom: int | None = Query(None),
    yearTo: int | None = Query(None),
    watchState: str | None = Query(None),
    favoritesOnly: bool = Query(False),
    artist: list[str] = Query(default=[]),
    albumArtist: list[str] = Query(default=[]),
    albumType: list[str] = Query(default=[]),
    includeFilterOptions: bool = Query(False),
    page: int = Query(1, ge=1),
    pageSize: int = Query(40, ge=1, le=100),
    sortBy: str | None = Query(None),
    sortOrder: str = Query("ascending"),
    view: str | None = Query(None),
    limit: int | None = Query(None, ge=1, le=100),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    effective_page_size = min(pageSize, limit) if limit is not None else pageSize
    result = await run_foreground(
        catalog.music_albums,
        account["id"],
        preferred,
        libraryId,
        page=page,
        page_size=effective_page_size,
        sort_by=sortBy,
        sort_order=sortOrder,
        genres=genre,
        official_ratings=officialRating,
        year_from=yearFrom,
        year_to=yearTo,
        watch_state=watchState,
        favorites_only=favoritesOnly,
        artists=artist,
        album_artists=albumArtist,
        album_types=albumType,
    )
    if includeFilterOptions:
        result["filterOptions"] = await run_foreground(
            catalog.library_filter_options,
            account["id"],
            preferred,
            libraryId,
            music_albums=True,
        )
    return _catalog_response(result, view)


@router.get("/api/catalog/music/albums/{release_id}")
async def music_album(
    release_id: str,
    request: Request,
    language: str | None = Query(None),
    view: str | None = Query(None),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    result = await run_foreground(
        catalog.music_album_detail, account["id"], release_id, preferred
    )
    return _catalog_response(result, view)


@router.get("/api/catalog/music/artists/{artist_id}")
async def music_artist(
    artist_id: str,
    request: Request,
    language: str | None = Query(None),
    view: str | None = Query(None),
    includeTracks: bool = Query(True),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    result = await run_foreground(
        catalog.music_artist_detail,
        account["id"],
        artist_id,
        preferred,
        include_tracks=includeTracks,
    )
    return _catalog_response(result, view)


@router.get("/api/catalog/music/artists/{artist_id}/tracks")
async def music_artist_tracks(
    artist_id: str,
    request: Request,
    language: str | None = Query(None),
    view: str | None = Query(None),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    result = await run_foreground(
        catalog.music_artist_tracks, account["id"], artist_id, preferred
    )
    return _catalog_response(result, view)


@router.get("/api/catalog/search")
async def search(
    request: Request,
    query: str = Query(..., min_length=1, max_length=200),
    language: str | None = Query(None),
    page: int = Query(1, ge=1),
    pageSize: int = Query(40, ge=1, le=100),
    view: str | None = Query(None),
    limit: int | None = Query(None, ge=1, le=100),
    type: str | None = Query(None),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    effective_page_size = min(pageSize, limit) if limit is not None else pageSize
    result = await run_foreground(
        catalog.search,
        account["id"],
        query,
        preferred,
        page,
        effective_page_size,
        type,
    )
    return _catalog_response(result, view)


@router.get("/api/catalog/favorites")
async def favorites(
    request: Request,
    language: str | None = Query(None),
    page: int = Query(1, ge=1),
    pageSize: int = Query(100, ge=1, le=100),
    sortBy: str = Query("title"),
    sortOrder: str = Query("ascending"),
    view: str | None = Query(None),
    limit: int | None = Query(None, ge=1, le=100),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    effective_page_size = min(pageSize, limit) if limit is not None else pageSize
    result = await run_foreground(
        catalog.favorites,
        account["id"],
        preferred,
        page,
        effective_page_size,
        sortBy,
        sortOrder,
    )
    return _catalog_response(result, view)


@router.get("/api/catalog/following")
async def following(request: Request, language: str | None = Query(None)):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    return await run_foreground(playlists.watchlist, account["id"], preferred)


@router.get("/api/account/playlists")
async def get_playlists(
    request: Request,
    language: str | None = Query(None),
    membershipSourceId: str | None = Query(None),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    return await run_foreground(
        playlists.list_playlists, account["id"], preferred, membershipSourceId
    )


@router.post("/api/account/playlists")
async def create_playlist(request: Request, view: str | None = Query(None)):
    if view not in (None, "summary"):
        raise HTTPException(400, "Unsupported playlist view.")
    account, _ = await _require_account(request)
    payload = await _bounded_json_object(request)
    preferred = await run_foreground(_preferred, account, payload.get("language"))
    return await run_control(
        playlists.create_playlist,
        account["id"],
        preferred,
        name=payload.get("name"),
        description=payload.get("description"),
        is_private=payload.get("isPrivate", True),
        entity_id=payload.get("entityId"),
        summary=view == "summary",
    )


@router.get("/api/account/playlists/{playlist_id}")
async def get_playlist(
    playlist_id: str,
    request: Request,
    language: str | None = Query(None),
    page: int | None = Query(None, ge=1),
    pageSize: int | None = Query(None, ge=1, le=100),
):
    if (page is None) != (pageSize is None):
        raise HTTPException(400, "page and pageSize must be provided together.")
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    return await run_foreground(
        playlists.get_playlist,
        account["id"],
        playlist_id,
        preferred,
        page=page,
        page_size=pageSize,
    )


@router.patch("/api/account/playlists/{playlist_id}")
async def update_playlist(
    playlist_id: str, request: Request, view: str | None = Query(None)
):
    if view not in (None, "summary"):
        raise HTTPException(400, "Unsupported playlist view.")
    account, _ = await _require_account(request)
    payload = await _bounded_json_object(request)
    preferred = await run_foreground(_preferred, account, payload.get("language"))
    return await run_control(
        playlists.update_playlist,
        account["id"],
        playlist_id,
        preferred,
        payload,
        summary=view == "summary",
    )


@router.delete("/api/account/playlists/{playlist_id}", status_code=204)
async def delete_playlist(playlist_id: str, request: Request):
    account, _ = await _require_account(request)
    await run_control(playlists.delete_playlist, account["id"], playlist_id)
    return Response(status_code=204)


@router.post("/api/account/playlists/{playlist_id}/items")
async def add_playlist_items(
    playlist_id: str, request: Request, view: str | None = Query(None)
):
    if view not in (None, "summary"):
        raise HTTPException(400, "Unsupported playlist view.")
    account, _ = await _require_account(request)
    payload = await _bounded_json_object(request)
    preferred = await run_foreground(_preferred, account, payload.get("language"))
    entity_ids = payload.get("entityIds")
    if entity_ids is None and payload.get("entityId") is not None:
        entity_ids = [payload["entityId"]]
    return await run_control(
        playlists.add_entities,
        account["id"],
        playlist_id,
        preferred,
        entity_ids,
        summary=view == "summary",
    )


@router.delete("/api/account/playlists/{playlist_id}/items/by-source/{source_id}")
async def remove_playlist_source(playlist_id: str, source_id: str, request: Request):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, None)
    return await run_control(
        playlists.remove_source, account["id"], playlist_id, source_id, preferred
    )


@router.delete("/api/account/playlists/{playlist_id}/items/{entry_id}")
async def remove_playlist_item(
    playlist_id: str, entry_id: str, request: Request, view: str | None = Query(None)
):
    if view not in (None, "summary"):
        raise HTTPException(400, "Unsupported playlist view.")
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, None)
    return await run_control(
        playlists.remove_entry,
        account["id"],
        playlist_id,
        entry_id,
        preferred,
        summary=view == "summary",
    )


@router.patch("/api/account/playlists/{playlist_id}/items/{entry_id}/move")
async def move_playlist_item(playlist_id: str, entry_id: str, request: Request):
    account, _ = await _require_account(request)
    payload = await _bounded_json_object(request)
    preferred = await run_foreground(_preferred, account, payload.get("language"))
    return await run_control(
        playlists.move_entry,
        account["id"],
        playlist_id,
        entry_id,
        preferred,
        before_entry_id=payload.get("beforeEntryId"),
        after_entry_id=payload.get("afterEntryId"),
    )


@router.put("/api/account/playlists/{playlist_id}/order")
async def reorder_playlist(playlist_id: str, request: Request):
    account, _ = await _require_account(request)
    payload = await _bounded_json_object(request)
    preferred = await run_foreground(_preferred, account, payload.get("language"))
    return await run_control(
        playlists.reorder_entries,
        account["id"],
        playlist_id,
        preferred,
        payload.get("entryIds"),
    )


@router.get("/api/shared/playlists/{share_token}")
async def get_shared_playlist(
    share_token: str,
    request: Request,
    language: str | None = Query(None),
    page: int | None = Query(None, ge=1),
    pageSize: int | None = Query(None, ge=1, le=100),
):
    if (page is None) != (pageSize is None):
        raise HTTPException(400, "page and pageSize must be provided together.")
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    return await run_foreground(
        playlists.get_shared_playlist,
        account["id"],
        share_token,
        preferred,
        page=page,
        page_size=pageSize,
    )


@router.get("/api/catalog/items/{entity_id}")
async def item(
    entity_id: str,
    request: Request,
    language: str | None = Query(None),
    view: str | None = Query(None),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    result = await run_foreground(catalog.item, account["id"], entity_id, preferred)
    return _catalog_response(result, view)


@router.get("/api/catalog/items/{entity_id}/similar")
async def similar(
    entity_id: str,
    request: Request,
    language: str | None = Query(None),
    view: str | None = Query(None),
    limit: int = Query(8, ge=1, le=40),
):
    account, _ = await _require_account(request)
    preferred = await run_foreground(_preferred, account, language)
    result = await run_foreground(
        catalog.similar, account["id"], entity_id, preferred, limit
    )
    return _catalog_response(result, view)


@router.get("/api/catalog/items/{entity_id}/metadata")
async def item_metadata(entity_id: str, request: Request, language: str = Query(...)):
    account, _ = await _require_account(request)
    return await run_foreground(
        catalog.metadata, account["id"], entity_id, language, include_credits=True
    )


@router.get("/api/catalog/items/{entity_id}/images/{image_type}")
async def item_image(
    entity_id: str, image_type: str, request: Request, language: str = Query(...)
):
    requested_version = request.query_params.get("v")
    requested_width = _requested_variant_width(request)
    account = await _require_image_access(request)
    provider_version = (
        requested_version
        if requested_version
        and licensed_artwork.VERSION_PATTERN.fullmatch(requested_version)
        else None
    )

    def resolve_cached_image() -> ArtworkVariantSource | None:
        row = catalog.require_entity(account["id"], entity_id)
        library_rows = catalog.db.execute(
            "SELECT directory FROM libraries WHERE id=?", (row[1],)
        )
        directory = (
            Path(library_rows[0][0]) if library_rows and library_rows[0][0] else None
        )
        if directory:
            for relative_path, content_hash in catalog.db.execute(
                "SELECT relative_path,quick_fingerprint FROM media_files WHERE entity_id=? AND role='image' ORDER BY relative_path COLLATE NOCASE",
                (entity_id,),
            ):
                candidate = directory / relative_path
                if local_artwork_type(candidate) == image_type and candidate.is_file():
                    cached = LocalArtworkCache(catalog.db).path(content_hash)
                    if cached and cached.is_file():
                        version = str(content_hash or "").strip()[:12]
                        if requested_version and requested_version != version:
                            raise HTTPException(
                                404, "Image version is no longer available."
                            )
                        return ArtworkVariantSource(
                            cached, version or source_version(cached)
                        )
                    raise HTTPException(404, "Image not found.")
        # The catalog selection is canonical. Request-time provider reselection
        # can disagree with the projection while a secondary provider refreshes
        # and would reject a valid versioned URL from the catalog payload.
        if catalog._has_table("catalog_artwork_selection"):
            projected = catalog.db.execute(
                "SELECT local_path,version FROM catalog_artwork_selection WHERE entity_id=? AND locale=? AND image_type=?",
                (entity_id, language, image_type),
            )
            if projected:
                selected_path, selected_version = projected[0]
                path = Path(selected_path) if selected_path else None
                if (
                    requested_version
                    and requested_version != selected_version
                    and (
                        provider_version is None
                        or (path is not None and path.is_file())
                    )
                ):
                    # Never serve different bytes on a stale client URL.
                    raise HTTPException(404, "Image version is no longer available.")
                if path is not None and path.is_file():
                    version = source_version(path, selected_version)
                    return ArtworkVariantSource(path, version)
                if requested_version and provider_version is None:
                    raise HTTPException(404, "Image version is no longer available.")
                return None
        # Legacy/cache-only fallback is used only when no canonical selection
        # exists. It never substitutes a different file for a versioned URL.
        image = catalog.selected_image(account["id"], entity_id, language, image_type)
        if image:
            provider = image.get("provider")
            provider_id = next(
                (
                    identity.get("id")
                    for identity in catalog._provider_ids(entity_id, row[3])
                    if identity.get("provider") == provider
                ),
                None,
            )
            rows = catalog.db.execute(
                "SELECT local_path FROM metadata_images WHERE provider=? AND entity_type=? AND provider_id=? AND image_type=? AND image_url=? AND local_path IS NOT NULL LIMIT 1",
                (provider, row[3], provider_id, image_type, image.get("url")),
            )
            if rows and rows[0][0] and Path(rows[0][0]).is_file():
                if requested_version:
                    raise HTTPException(404, "Image version is no longer available.")
                path = Path(rows[0][0])
                return ArtworkVariantSource(path, source_version(path))
        if requested_version and provider_version is None:
            raise HTTPException(404, "Image version is no longer available.")
        return None

    cached_image = await run_control(resolve_cached_image)
    if cached_image:
        return await _artwork_file_response(
            cached_image, requested_width, requested_version
        )
    if image_type == "Primary" and (requested_version is None or provider_version):
        references = await run_control(
            catalog.artist_artwork_references, account["id"], entity_id
        )
        providers = {
            utaite_artwork.NAME: utaite_artwork.lookup,
            deezer_artwork.NAME: deezer_artwork.lookup,
        }
        for provider, remote_id in references:
            result = await asyncio.to_thread(
                providers[provider].get, remote_id, catalog.db, version=provider_version
            )
            if result is None:
                continue
            data, media_type, version = result
            return Response(
                data,
                media_type=media_type,
                headers={
                    "Cache-Control": (
                        "private, max-age=31536000, immutable"
                        if provider_version
                        else "private, max-age=300"
                    ),
                    "ETag": f'"{version}"',
                    "X-Content-Type-Options": "nosniff",
                },
            )
    if requested_version is not None:
        raise HTTPException(404, "Image version is no longer available.")
    return Response(
        status_code=202,
        headers={"Retry-After": "2", "X-ZenStream-Image-State": "pending"},
    )


@router.get("/api/catalog/items/{entity_id}/people/{person_id}/image")
async def person_image(entity_id: str, person_id: str, request: Request):
    requested_version = request.query_params.get("v")
    requested_width = _requested_variant_width(request)
    account = await _require_image_access(request)
    image = await run_control(
        catalog.person_image_source, account["id"], entity_id, person_id
    )
    if image is None:
        raise HTTPException(404, "Person image not found.")
    path, version = image
    if requested_version and requested_version != version:
        raise HTTPException(404, "Image version is no longer available.")
    return await _artwork_file_response(
        ArtworkVariantSource(path, version), requested_width, requested_version
    )


@router.get("/api/catalog/items/{entity_id}/detail")
async def item_detail(
    entity_id: str,
    request: Request,
    language: str | None = Query(None),
    seasonId: str | None = Query(None),
    section: str | None = Query(None),
    page: int = Query(1, ge=1),
    pageSize: int = Query(40, ge=1, le=100),
    view: str | None = Query(None),
    limit: int | None = Query(None, ge=1, le=100),
):
    account, _ = await _require_account(request)
    effective_page_size = min(pageSize, limit) if limit is not None else pageSize

    def load_detail():
        # Resolve the locale in the same foreground job as the catalog reads.
        result = catalog.detail(
            account["id"],
            entity_id,
            _preferred(account, language),
            seasonId,
            section,
            page,
            effective_page_size,
        )
        if (
            section in {None, "header"}
            and view != "card"
            and result.get("item", {}).get("type") in {"movie", "episode"}
        ):
            source = None
            try:
                source = media.stored_detail_source(entity_id)
            except (ValueError, TypeError, AttributeError, KeyError):
                logger.warning("Invalid stored track data for %s", entity_id)
            if source:
                result["playbackSource"] = source
            else:
                # Distinguish an unprobed item from a legacy server without this feature.
                result["playbackSourcePending"] = True
                media.schedule_detail_source(entity_id)
        return result

    result = await run_foreground(load_detail)
    return _catalog_response(result, view)


@router.patch("/api/catalog/items/{entity_id}/state")
async def update_item_state(entity_id: str, request: Request):
    account, _ = await _require_account(request)
    state = await request.json()
    return await run_control(catalog.update_state, account["id"], entity_id, state)


@router.patch("/api/catalog/items/{entity_id}/progress")
async def update_item_progress(entity_id: str, request: Request):
    account, _ = await _require_account(request)
    progress = await _bounded_json_object(request)
    return await run_control(
        catalog.update_progress, account["id"], entity_id, progress
    )


@router.post("/api/catalog/items/{entity_id}/play-start")
async def record_item_play_start(entity_id: str, request: Request):
    account, _ = await _require_account(request)
    payload = await _bounded_json_object(request)
    return await run_control(
        catalog.record_play_start, account["id"], entity_id, payload
    )


@router.delete("/api/account/watch-history", status_code=204)
async def clear_watch_history(request: Request):
    account, _ = await _require_account(request)
    await run_control(catalog.clear_watch_history, account["id"])


@router.post("/api/playback/items/{entity_id}/negotiate")
async def negotiate_playback(entity_id: str, request: Request):
    account, token = await _require_account(request)
    session_id = await run_auth(session_id_for_token, token)
    return await run_foreground(
        media.negotiate,
        account["id"],
        entity_id,
        await request.json(),
        session_id,
        _client_address(request),
    )


@router.post("/api/playback/items/{entity_id}/access")
async def refresh_playback_access(entity_id: str, request: Request):
    account, token = await _require_account(request)
    auth_session_id = await run_auth(session_id_for_token, token)
    if not auth_session_id:
        raise HTTPException(401, "Authentication required.")
    data = await _bounded_json_object(request)
    return await run_foreground(
        media.refresh_access,
        account["id"],
        entity_id,
        data.get("sourceId"),
        data.get("sessionId"),
        auth_session_id,
        data.get("playbackAccessMode"),
        data.get("playbackLeaseToken"),
    )


def notify_playback_viewer_command(viewer_id: str) -> None:
    """Wake a connected viewer to check for a queued admin command."""
    if signal := _viewer_control_connections.get(viewer_id):
        signal.set()


def _keep_viewer_control_open(
    user_id: str, auth_session_id: str, viewer_id: str
) -> None:
    """Check the authenticated session and viewer before sending controls."""
    if not Account().session_is_valid(auth_session_id, user_id):
        raise LookupError("Playback viewer credentials are no longer valid.")
    PlaybackViewerStore().keep_viewer_control_open(user_id, auth_session_id, viewer_id)


def _record_hls_segment(user_id: str, viewer_id: str, worker_id: str) -> None:
    try:
        PlaybackViewerStore().touch_stream(user_id, viewer_id, worker_id)
    except Exception:
        logger.exception("Unable to record HLS viewer activity")


@router.websocket("/api/ws/playback/viewers/{viewer_id}")
async def playback_viewer_socket(websocket: WebSocket, viewer_id: str):
    """Exchange player state, keepalives, and commands with a video viewer."""
    try:
        identity = await run_auth(websocket_identity, websocket)
    except WorkerLaneOverloaded:
        await websocket.accept()
        await websocket.close(code=1013)
        return
    if not identity:
        await websocket.close(code=1008)
        return
    account, auth_session_id = identity
    ids = (account["id"], auth_session_id, viewer_id)
    signal = asyncio.Event()
    receive = None
    wake = None
    await websocket.accept()
    try:
        await run_control(_keep_viewer_control_open, *ids)
        existing = _viewer_control_connections.get(viewer_id)
        _viewer_control_connections[viewer_id] = signal
        if existing is not None:
            existing.set()
        await websocket.send_json(
            {
                "type": "ready",
                "keepaliveIntervalMs": VIEWER_SOCKET_KEEPALIVE_SECONDS * 1_000,
            }
        )
        sent_commands: set[str] = set()
        receive = asyncio.create_task(websocket.receive())
        wake = asyncio.create_task(signal.wait())
        signal.set()
        next_check = time.monotonic() + VIEWER_SOCKET_KEEPALIVE_SECONDS
        while _viewer_control_connections.get(viewer_id) is signal:
            done, _ = await asyncio.wait(
                (receive, wake),
                timeout=max(0, next_check - time.monotonic()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if _viewer_control_connections.get(viewer_id) is not signal:
                await websocket.close(code=1000, reason="Replaced")
                return
            if time.monotonic() >= next_check:
                await run_control(_keep_viewer_control_open, *ids)
                await websocket.send_json({"type": "ping"})
                next_check = time.monotonic() + VIEWER_SOCKET_KEEPALIVE_SECONDS
            payload = {}
            if receive in done:
                frame = receive.result()
                if frame["type"] == "websocket.disconnect":
                    return
                raw = frame.get("text")
                if raw is None:
                    await websocket.close(code=1003)
                    return
                if len(raw) > AUTH_BODY_LIMIT_BYTES:
                    await websocket.close(code=1009)
                    return
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    await websocket.close(code=1008)
                    return
                receive = asyncio.create_task(websocket.receive())
            if wake in done:
                signal.clear()
                wake = asyncio.create_task(signal.wait())
            if done:
                result = await run_foreground(
                    _heartbeat_playback_viewer, *ids, payload, socket_control=True
                )
                pending = result["commands"]
                new_commands = [
                    command for command in pending if command["id"] not in sent_commands
                ]
                sent_commands = {command["id"] for command in pending}
                if new_commands:
                    await websocket.send_json(
                        {"type": "commands", "commands": new_commands}
                    )
    except WebSocketDisconnect:
        pass
    except LookupError:
        await websocket.close(code=1008)
    except (ValueError, TypeError):
        await websocket.close(code=1007)
    except HTTPException:
        await websocket.close(code=1013)
    finally:
        if _viewer_control_connections.get(viewer_id) is signal:
            del _viewer_control_connections[viewer_id]
        for task in (receive, wake):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, WebSocketDisconnect):
                    await task


@router.post("/api/playback/viewers/{viewer_id}/heartbeat")
async def playback_viewer_heartbeat(viewer_id: str, request: Request):
    account, token = await _require_account(request)
    auth_session_id = await run_auth(session_id_for_token, token)
    if not auth_session_id:
        raise HTTPException(401, "Authentication required.")
    try:
        return await run_foreground(
            _heartbeat_playback_viewer,
            account["id"],
            auth_session_id,
            viewer_id,
            await _bounded_json_object(request),
            _client_address(request),
        )
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.delete("/api/playback/viewers/{viewer_id}")
async def end_playback_viewer(viewer_id: str, request: Request):
    account, token = await _require_account(request)
    auth_session_id = await run_auth(session_id_for_token, token)
    if not auth_session_id:
        raise HTTPException(401, "Authentication required.")
    try:
        result = await run_foreground(
            _end_playback_viewer_sync,
            account["id"],
            auth_session_id,
            viewer_id,
        )
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    if result.get("stopWorker") and result.get("workerSessionId"):
        await run_control(
            media.cancel_session, account["id"], result["workerSessionId"]
        )
    return result


@router.get("/api/playback/items/{entity_id}/source")
async def playback_source_metadata(entity_id: str, request: Request):
    account, _ = await _require_account(request)
    return await run_foreground(media.source_metadata, account["id"], entity_id)


@router.get("/api/playback/items/{entity_id}/trickplay")
async def trickplay_manifest(
    entity_id: str, request: Request, sourceId: str | None = Query(None)
):
    account, token = await _require_account(request)
    session_id = await run_auth(session_id_for_token, token)
    await run_control(catalog.require_entity, account["id"], entity_id)
    payload = await run_foreground(
        trickplay.manifest, account["id"], entity_id, sourceId, session_id
    )
    if payload["state"] != "ready":
        return Response(
            content=json.dumps(payload),
            status_code=202,
            headers={"Retry-After": "5"},
            media_type="application/json",
        )
    return payload


@router.get("/api/playback/items/{entity_id}/segments")
async def playback_segments(
    entity_id: str, request: Request, sourceId: str | None = Query(None)
):
    account, _ = await _require_account(request)
    await run_control(catalog.require_entity, account["id"], entity_id)
    return await run_control(intro_outro.segments, entity_id, sourceId)


@router.get("/api/playback/items/{entity_id}/trickplay/{generation}/{sheet_index}.webp")
async def trickplay_sheet(
    entity_id: str, generation: str, sheet_index: int, request: Request
):
    account = await _require_access(request)
    await run_control(catalog.require_entity, account["id"], entity_id)
    path = await run_control(trickplay.sheet_path, entity_id, generation, sheet_index)
    return FileResponse(
        path,
        media_type="image/webp",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.api_route("/api/playback/items/{entity_id}/stream", methods=["GET", "HEAD"])
async def direct_stream(entity_id: str, request: Request):
    account = await _require_access(request)
    media_source_id = request.query_params.get("sourceId")
    path, size, media_type = await run_control(
        _direct_path_and_metadata, account["id"], entity_id, media_source_id
    )
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(size)}
    range_header = request.headers.get("range")
    if not range_header:
        if request.method == "HEAD":
            return Response(status_code=200, headers=headers, media_type=media_type)
        return FileResponse(
            path, media_type=media_type, headers={"Accept-Ranges": "bytes"}
        )
    if not range_header.startswith("bytes=") or "," in range_header:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    start_text, _, end_text = range_header[6:].partition("-")
    try:
        if start_text:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
        else:
            suffix = int(end_text)
            start = max(0, size - suffix)
            end = size - 1
    except ValueError:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    if size == 0 or start < 0 or start >= size or end < start:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    end = min(end, size - 1)
    length = end - start + 1
    headers.update(
        {
            "Content-Length": str(length),
            "Content-Range": f"bytes {start}-{end}/{size}",
        }
    )
    if request.method == "HEAD":
        return Response(status_code=206, headers=headers, media_type=media_type)

    def chunks():
        with path.open("rb") as stream:
            stream.seek(start)
            remaining = length
            while remaining:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        chunks(), status_code=206, headers=headers, media_type=media_type
    )


@router.get("/api/playback/sessions/{session_id}/{filename}")
async def playback_output(session_id: str, filename: str, request: Request):
    account = await _require_access(request)
    logger.debug(
        "playback output request session_id=%s filename=%s user_id=%s",
        session_id,
        filename,
        account["id"],
    )
    path = await run_control(
        media.session_file, account["id"], session_id, filename, wait_for_segment=False
    )
    if path is None:
        # A queued request must check session validity again before it waits.
        path = await run_hls_wait(
            media.session_file, account["id"], session_id, filename
        )
    if path.suffix.lower() == ".m3u8":
        access = request.query_params.get("access") or ""
        playlist = await run_control(_read_playlist, path, access)
        return Response(playlist, media_type="application/vnd.apple.mpegurl")
    logger.debug(
        "playback segment response session_id=%s filename=%s user_id=%s",
        session_id,
        filename,
        account["id"],
    )
    viewer_id = getattr(request.state, "playback_viewer_id", None)
    background = None
    if viewer_id and PlaybackViewerStore.should_touch_stream(viewer_id):
        background = BackgroundTask(
            _record_hls_segment, account["id"], viewer_id, session_id
        )
    return FileResponse(path, media_type="video/mp2t", background=background)


@router.get("/api/playback/sessions/{session_id}")
async def playback_session_status(session_id: str, request: Request):
    account = await _require_access(request)
    logger.debug(
        "playback status request session_id=%s user_id=%s", session_id, account["id"]
    )
    return await run_control(media.session_status, account["id"], session_id)


@router.delete("/api/playback/sessions/{session_id}")
async def cancel_playback_session(session_id: str, request: Request):
    account = await _require_access(request)
    await run_control(media.cancel_session, account["id"], session_id)
    return {"sessionId": session_id, "sessionState": "stopping"}


def _lyrics_to_vtt(source: Path) -> str:
    return lyrics_to_vtt(source.read_text(encoding="utf-8-sig", errors="replace"))


@router.get(
    "/api/playback/items/{entity_id}/lyrics",
    responses={503: {"description": "The NetEase lyrics provider is unavailable."}},
)
async def playback_lyrics(
    entity_id: str,
    request: Request,
    fallback: Annotated[
        LyricsFallback | None,
        Query(description="Look up NetEase lyrics when the track has no local lyrics."),
    ] = None,
):
    account = await _require_access(request)
    result = await run_control(media.lyrics, account["id"], entity_id)
    if result["lyrics"] is None and fallback == "netease" and netease_enabled():
        track = await run_control(catalog.item, account["id"], entity_id, "en")
        try:
            result["lyrics"] = await fetch_netease_lyrics(track)
        except NetEaseUnavailable as exc:
            raise HTTPException(
                503, "NetEase lyrics are temporarily unavailable."
            ) from exc
    return result


def _prepare_subtitle(
    account_id: str, entity_id: str, media_file_id: str
) -> dict[str, object]:
    """Authorize and prepare all subtitle filesystem/cache work in one worker."""
    catalog.require_entity(account_id, entity_id)
    rows = catalog.db.execute(
        "SELECT f.relative_path,l.directory,f.role FROM media_files f JOIN library_entities e ON e.id=f.entity_id JOIN libraries l ON l.id=e.library_id WHERE f.id=? AND f.entity_id=? AND f.role IN ('subtitle','lyrics')",
        (media_file_id, entity_id),
    )
    if not rows:
        raise HTTPException(404, "Subtitle track not found.")
    source = Path(rows[0][1]) / rows[0][0]
    role = rows[0][2]
    if role == "lyrics":
        target_root = Path(catalog.db.db_file).parent / "subtitle-cache"
        target_root.mkdir(parents=True, exist_ok=True)
        target = target_root / f"{hashlib.sha256(str(source).encode()).hexdigest()}.vtt"
        if (
            not target.is_file()
            or target.stat().st_mtime_ns < source.stat().st_mtime_ns
        ):
            target.write_text(_lyrics_to_vtt(source), encoding="utf-8")
        return {"path": target, "convert": False}
    if source.suffix.lower() == ".vtt":
        return {"path": source, "convert": False}
    executable = ffmpeg_path()
    if not executable:
        raise HTTPException(503, "FFmpeg is not available.")
    target_root = Path(catalog.db.db_file).parent / "subtitle-cache"
    target_root.mkdir(parents=True, exist_ok=True)
    target = target_root / f"{hashlib.sha256(str(source).encode()).hexdigest()}.vtt"
    return {
        "path": target,
        "convert": not target.is_file()
        or target.stat().st_mtime_ns < source.stat().st_mtime_ns,
        "source": source,
        "executable": executable,
    }


@router.get("/api/playback/items/{entity_id}/subtitles/{media_file_id}.vtt")
async def subtitle(entity_id: str, media_file_id: str, request: Request):
    account = await _require_access(request)
    prepared = await run_control(
        _prepare_subtitle, account["id"], entity_id, media_file_id
    )
    target = prepared["path"]
    if prepared["convert"]:
        try:
            completed = await run_foreground(
                subprocess.run,
                [
                    prepared["executable"],
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(prepared["source"]),
                    str(target),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise HTTPException(
                422, "Subtitle track could not be converted."
            ) from error
        if completed.returncode != 0:
            raise HTTPException(422, "Subtitle track could not be converted.")
    return FileResponse(target, media_type="text/vtt")


@router.get("/api/admin/users")
async def admin_users(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await run_auth(authenticate_admin_request, request, TOKEN)
    return {"users": await run_control(Account().list)}


@router.get("/api/admin/users/{user_id}/avatar")
async def admin_user_avatar(user_id: str, request: Request):
    await run_auth(authenticate_admin_request, request)
    requested_version = request.query_params.get("v") or None
    result = await run_control(_resolve_avatar, user_id, requested_version)
    return _avatar_file_response(result, requested_version)


@router.post("/api/admin/users", status_code=201)
async def create_user(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await run_auth(authenticate_admin_request, request, TOKEN)
    data = await _bounded_json_object(request)
    try:
        return await run_auth(
            Account().create,
            str(data.get("username") or ""),
            str(data.get("password") or ""),
            subtitle_permissions=data.get("subtitlePermissions"),
        )
    except (TypeError, ValueError) as error:
        raise HTTPException(400, str(error)) from error


@router.put("/api/admin/users/{user_id}/libraries")
async def set_user_libraries(
    user_id: str,
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    actor, _ = await run_auth(require_browser_administrator, request)
    data = await _bounded_json_object(request)
    proof = _account_reauthentication(request, data)
    try:
        return {
            "libraryIds": await run_auth(
                Account().set_library_ids,
                user_id,
                data.get("libraryIds") or [],
                actor_id=actor["id"],
                current_password=proof,
            )
        }
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.put("/api/admin/users/{user_id}/subtitle-permissions")
async def set_user_subtitle_permissions(user_id: str, request: Request):
    actor, _ = await run_auth(require_browser_administrator, request)
    data = await _bounded_json_object(request)
    proof = _account_reauthentication(request, data)
    try:
        return await run_auth(
            Account().set_subtitle_permissions,
            user_id,
            data.get("subtitlePermissions"),
            actor_id=actor["id"],
            current_password=proof,
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


def _account_reauthentication(request: Request, data: dict) -> str | None:
    password = data.get("currentPassword")
    if password is not None:
        if not isinstance(password, str):
            raise HTTPException(400, "Current password must be text.")
        _enforce_rate_limit(request, "administrator-reauthentication", 15)
    return password


@router.post("/api/admin/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: str,
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    actor, _ = await run_auth(require_browser_administrator, request)
    data = await _bounded_json_object(request)
    proof = _account_reauthentication(request, data)
    try:
        return await run_auth(
            Account().set_password,
            user_id,
            str(data.get("password") or ""),
            actor_id=actor["id"],
            current_password=proof,
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.patch("/api/admin/users/{user_id}")
async def update_user(
    user_id: str,
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    actor, _ = await run_auth(require_browser_administrator, request)
    data = await _bounded_json_object(request)
    disabled = data.get("disabled")
    if type(disabled) is not bool:
        raise HTTPException(400, "Disabled must be true or false.")
    proof = _account_reauthentication(request, data)
    try:
        return await run_auth(
            Account().set_disabled,
            user_id,
            disabled,
            actor_id=actor["id"],
            current_password=proof,
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except sqlite3.IntegrityError as error:
        raise HTTPException(
            409, "Keep at least one enabled root administrator."
        ) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except KeyError as error:
        raise HTTPException(404, str(error)) from error


@router.delete("/api/admin/users/{user_id}", status_code=204)
async def delete_user(
    user_id: str,
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    actor, _ = await run_auth(require_browser_administrator, request)
    proof = _account_reauthentication(
        request, await _bounded_json_object(request, allow_empty=True)
    )
    try:
        removed = await run_auth(
            Account().delete, user_id, actor_id=actor["id"], current_password=proof
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except sqlite3.IntegrityError as error:
        raise HTTPException(
            409, "Keep at least one enabled root administrator."
        ) from error
    except KeyError as error:
        raise HTTPException(404, "User not found.") from error
    if not removed:
        raise HTTPException(404, "User not found.")


@router.put("/api/admin/users/{user_id}/role")
async def update_user_role(user_id: str, request: Request):
    actor, _ = await run_auth(require_browser_administrator, request, root=True)
    data = await _bounded_json_object(request)
    proof = _account_reauthentication(request, data)
    if proof is None:
        raise HTTPException(403, "Reauthentication is required.")
    try:
        role = await run_auth(
            Account().set_role,
            user_id,
            str(data.get("role") or ""),
            actor_id=actor["id"],
            current_password=proof,
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except sqlite3.IntegrityError as error:
        raise HTTPException(
            409, "Keep at least one enabled root administrator."
        ) from error
    except KeyError as error:
        raise HTTPException(404, "User not found.") from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return {"role": role}
