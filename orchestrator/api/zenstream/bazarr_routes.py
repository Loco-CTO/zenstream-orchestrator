from __future__ import annotations

from threading import BoundedSemaphore

from app.bazarr import (
    BazarrConnectionStore,
    BazarrError,
    BazarrMatchError,
    BazarrSubtitleService,
)
from app.client_auth import administrator_origin_allowed, bearer_token, require_account
from app.foreground import run_auth, run_control, run_foreground
from app.logging_config import get_logger
from app.models.account import Account
from app.subtitle_upload_service import upload as _upload
from app.subtitle_upload_service import upload_options as _upload_options
from app.subtitle_upload_service import upload_status as _upload_status
from app.subtitle_upload_validation import (
    MAX_SUBTITLE_BYTES,
    SubtitleUploadError,
    read_subtitle_upload,
)
from fastapi import APIRouter, HTTPException, Query, Request, Response
from starlette.datastructures import UploadFile

from api.zenstream.library_routes import authenticate_admin_request

router = APIRouter()
logger = get_logger("bazarr_routes")
_upload_slots = BoundedSemaphore(4)
_MAX_MULTIPART_BYTES = MAX_SUBTITLE_BYTES + 65536


async def _require_account(request: Request) -> tuple[dict, str]:
    return await run_auth(require_account, request)


async def _require_admin(request: Request) -> None:
    await run_auth(authenticate_admin_request, request)


def _provider_error(error: BazarrError) -> HTTPException:
    if isinstance(error, BazarrMatchError):
        return HTTPException(
            409,
            detail={"code": error.code, "message": str(error)},
        )
    return HTTPException(502, "The subtitle downloader request failed.")


def _status(user_id: str, entity_id: str, source_id: str | None) -> dict:
    return BazarrSubtitleService().status(user_id, entity_id, source_id)


def _search(user_id: str, entity_id: str, source_id: str) -> dict:
    return BazarrSubtitleService().search(user_id, entity_id, source_id)


def _download(user_id: str, entity_id: str, source_id: str, match_id: str) -> dict:
    return BazarrSubtitleService().download(user_id, entity_id, source_id, match_id)


def _public_settings() -> dict:
    return BazarrConnectionStore().public()


def _save_settings(data: dict) -> dict:
    saved = BazarrConnectionStore().save(data)
    try:
        from app.jobs import scheduler

        scheduler.enqueue_bazarr_sync()
    except Exception:
        logger.warning(
            "could not queue Bazarr mapping sync after settings save",
            exc_info=True,
        )
    return saved


@router.get("/api/catalog/items/{entity_id}/bazarr/status")
async def bazarr_status(
    entity_id: str,
    request: Request,
    sourceId: str | None = Query(None),
):
    account, _ = await _require_account(request)
    try:
        return await run_foreground(
            _status,
            account["id"],
            entity_id,
            sourceId,
        )
    except BazarrError as error:
        raise _provider_error(error) from error


@router.post("/api/catalog/items/{entity_id}/bazarr/search")
async def bazarr_search(entity_id: str, request: Request):
    account, _ = await _require_account(request)
    data = await request.json()
    if not isinstance(data, dict) or not str(data.get("sourceId") or "").strip():
        raise HTTPException(400, "sourceId is required.")
    try:
        return await run_foreground(
            _search,
            account["id"],
            entity_id,
            str(data["sourceId"]),
        )
    except BazarrError as error:
        raise _provider_error(error) from error


@router.post("/api/catalog/items/{entity_id}/bazarr/download")
async def bazarr_download(entity_id: str, request: Request):
    account, _ = await _require_account(request)
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(400, "Subtitle download request must be an object.")
    source_id = str(data.get("sourceId") or "").strip()
    match_id = str(data.get("matchId") or "").strip()
    if not source_id or not match_id:
        raise HTTPException(400, "sourceId and matchId are required.")
    try:
        return await run_foreground(
            _download,
            account["id"],
            entity_id,
            source_id,
            match_id,
        )
    except BazarrError as error:
        raise _provider_error(error) from error


@router.post(
    "/api/catalog/items/{entity_id}/bazarr/upload",
    status_code=202,
)
async def bazarr_upload(entity_id: str, request: Request):
    """Submit a validated upload to Bazarr's asynchronous queue."""
    account, _ = await _require_account(request)
    if not bearer_token(
        request.headers.get("authorization")
    ) and not administrator_origin_allowed(request):
        raise HTTPException(403, "Cross-site subtitle upload rejected.")
    permissions = await run_auth(Account().subtitle_permissions, account["id"])
    if not permissions["allowSubtitleUploads"]:
        raise HTTPException(403, "Subtitle upload is not permitted.")
    if not _upload_slots.acquire(blocking=False):
        raise HTTPException(429, "Too many subtitle uploads are in progress.")
    try:
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
                if declared < 0:
                    raise ValueError
            except ValueError as error:
                raise HTTPException(400, "Invalid Content-Length header.") from error
            if declared > _MAX_MULTIPART_BYTES:
                raise HTTPException(413, "Subtitle upload is too large.")
        body = bytearray()
        async for chunk in request.stream():
            if len(chunk) > _MAX_MULTIPART_BYTES - len(body):
                raise HTTPException(413, "Subtitle upload is too large.")
            body.extend(chunk)
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        bounded_request = Request(request.scope, receive=receive)
        async with bounded_request.form(max_files=1, max_fields=5) as form:
            required = {"sourceId", "language", "forced", "hi", "file"}
            if set(form.keys()) not in (required, required | {"replace"}):
                raise HTTPException(400, "Invalid subtitle upload fields.")
            if any(len(form.getlist(key)) != 1 for key in form):
                raise HTTPException(400, "Duplicate subtitle upload fields.")
            source_id, language, forced, hi, upload = (
                form["sourceId"],
                form["language"],
                form["forced"],
                form["hi"],
                form["file"],
            )
            replace = form.get("replace", "false")
            if (
                not isinstance(source_id, str)
                or not source_id.strip()
                or not isinstance(language, str)
                or not language.strip()
                or forced not in {"true", "false"}
                or hi not in {"true", "false"}
                or replace not in {"true", "false"}
                or not isinstance(upload, UploadFile)
            ):
                raise HTTPException(400, "Invalid subtitle upload fields.")
            try:
                filename, content = await read_subtitle_upload(upload)
            except SubtitleUploadError as error:
                raise HTTPException(400, str(error)) from error
        permissions = await run_auth(Account().subtitle_permissions, account["id"])
        if not permissions["allowSubtitleUploads"]:
            raise HTTPException(403, "Subtitle upload is not permitted.")
        try:
            return await run_foreground(
                _upload,
                account["id"],
                entity_id,
                source_id,
                language,
                forced == "true",
                hi == "true",
                filename,
                content,
                replace == "true",
            )
        except BazarrError as error:
            raise _provider_error(error) from error
    finally:
        _upload_slots.release()


@router.get("/api/catalog/items/{entity_id}/bazarr/upload/options")
async def bazarr_upload_options(
    entity_id: str, request: Request, response: Response, sourceId: str
):
    account, _ = await _require_account(request)
    permissions = await run_auth(Account().subtitle_permissions, account["id"])
    if not permissions["allowSubtitleUploads"]:
        raise HTTPException(403, "Subtitle upload is not permitted.")
    if not sourceId.strip():
        raise HTTPException(400, "sourceId is required.")
    try:
        result = await run_foreground(
            _upload_options, account["id"], entity_id, sourceId
        )
    except BazarrError as error:
        raise _provider_error(error) from error
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/api/catalog/items/{entity_id}/bazarr/upload/status")
async def bazarr_upload_status(entity_id: str, request: Request, sourceId: str):
    account, _ = await _require_account(request)
    try:
        return await run_foreground(_upload_status, account["id"], entity_id, sourceId)
    except BazarrError as error:
        raise _provider_error(error) from error


@router.get("/api/admin/bazarr/settings")
async def get_bazarr_settings(request: Request):
    await _require_admin(request)
    return await run_control(_public_settings)


@router.put("/api/admin/bazarr/settings")
async def update_bazarr_settings(request: Request):
    await _require_admin(request)
    data = await request.json()
    try:
        return await run_control(_save_settings, data)
    except (TypeError, ValueError) as error:
        raise HTTPException(400, str(error)) from error
