import asyncio
import contextlib
import faulthandler
import os
import sys
import time
from contextlib import asynccontextmanager

from api.zenstream.application_routes import (
    _static_roots,
    hub,
)
from api.zenstream.application_routes import (
    router as application_router,
)
from api.zenstream.bazarr_routes import router as bazarr_router
from api.zenstream.calendar_routes import router as calendar_router
from api.zenstream.client_routes import prune_rate_limit_events
from api.zenstream.client_routes import router as client_router
from api.zenstream.documentation_routes import router as documentation_router
from api.zenstream.library_routes import router as library_router
from api.zenstream.lumi_routes import router as lumi_router
from api.zenstream.notification_routes import router as notification_router
from api.zenstream.offline_routes import router as offline_router
from api.zenstream.openapi import OPENAPI_DESCRIPTION, OPENAPI_TAGS, install_openapi
from api.zenstream.webhook_routes import router as webhook_router
from app.artwork_variants import queue_selected, record_sweep_error
from app.artwork_variants import stop_all as stop_artwork_variants
from app.catalog_read_model import CatalogReadModel
from app.client_auth import browser_origin_regex, browser_origins
from app.config import Config, load_config
from app.deployment_privacy import DeploymentFastAPI
from app.discord_webhooks import run_dispatcher as run_discord_dispatcher
from app.foreground import (
    active_auth_work,
    active_control_work,
    active_requests,
    run_auth,
    run_control,
    wait_for_shutdown,
)
from app.foreground import (
    metrics as foreground_metrics,
)
from app.foreground import shutdown as shutdown_foreground
from app.jobs import scheduler as job_scheduler
from app.library import runtime as library_runtime
from app.logging_config import get_logger
from app.lumi_host import lumi_host
from app.metadata_services import asset_executor
from app.models.account import Account
from app.offline_runtime import runtime as offline_runtime
from app.playback import PlaybackManager
from app.resource_retention import run_resource_retention
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from version import __version__

request_logger = get_logger("http")
event_loop_logger = get_logger("event_loop")


def _authenticate_bearer(token: str):
    return Account().authenticate_token(token)


def _database_metrics():
    instance = Config._instance
    return instance.database.metrics() if instance is not None else {}


_SECRET_KEY_PLACEHOLDER = "replace-with-a-random-secret"


def _validate_secret_key(secret_key: str | None) -> None:
    if not secret_key or not secret_key.strip():
        raise RuntimeError("Environment variable `SECRET_KEY` not set")
    if secret_key.strip() == _SECRET_KEY_PLACEHOLDER:
        raise RuntimeError(
            "Environment variable `SECRET_KEY` must be replaced with a random secret; "
            "the documented placeholder is not allowed"
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_config()
    _validate_secret_key(os.getenv("SECRET_KEY"))
    await asyncio.to_thread(CatalogReadModel().bootstrap)
    await lumi_host.load_saved_integration()
    library_runtime.start()
    job_scheduler.start()
    offline_runtime.start()

    async def maintain_sessions():
        while True:
            await asyncio.sleep(60)
            prune_rate_limit_events()
            try:
                dispatcher_running = await run_control(library_runtime.ensure_running)
                if not dispatcher_running:
                    request_logger.warning(
                        "library job dispatcher is not running diagnostics=%s",
                        library_runtime.diagnostics(),
                    )
                await run_control(Account.flush_session_activity)
                await run_control(run_resource_retention, job_scheduler.store)
            except Exception:
                # Maintenance is best-effort and must remain alive after a
                # transient database/control-lane failure.
                request_logger.warning(
                    "periodic resource maintenance failed", exc_info=True
                )

    async def prewarm_artwork():
        while True:
            try:
                diagnostics = await run_control(
                    queue_selected, Config().database, asset_executor
                )
                request_logger.debug(
                    "artwork variant prewarm sources=%s queued=%s active=%s files=%s bytes=%s pruned=%s",
                    diagnostics.get("sources", 0),
                    diagnostics.get("queued", 0),
                    diagnostics.get("active", 0),
                    diagnostics.get("files", 0),
                    diagnostics.get("bytes", 0),
                    diagnostics.get("pruned", 0),
                )
            except Exception as error:
                # Prewarming is best-effort. A scan or transient database
                # failure must not affect catalog availability or cleanup.
                record_sweep_error(Config().database, error)
                request_logger.warning(
                    "periodic artwork variant prewarm failed", exc_info=True
                )
            await asyncio.sleep(300)

    async def monitor_event_loop():
        """Report event-loop stalls without adding work to request handlers."""
        loop = asyncio.get_running_loop()
        interval = 0.1
        expected = loop.time() + interval
        while True:
            await asyncio.sleep(interval)
            current = loop.time()
            lag = current - expected
            if lag >= 0.25:
                socket_metrics = await hub.queue_metrics()
                event_loop_logger.warning(
                    "event loop lag lag_ms=%.1f foreground_active=%s control_active=%s auth_active=%s foreground_metrics=%s sqlite_metrics=%s library_metrics=%s websocket_metrics=%s",
                    lag * 1000,
                    active_requests(),
                    active_control_work(),
                    active_auth_work(),
                    foreground_metrics(),
                    _database_metrics(),
                    library_runtime.diagnostics(),
                    socket_metrics,
                )
            expected = current + interval

    async def event_loop_traceback_watchdog():
        """Dump thread stacks if the loop cannot re-arm the native timer for 5s."""
        try:
            while True:
                faulthandler.dump_traceback_later(5.0, repeat=True, file=sys.stderr)
                await asyncio.sleep(1.0)
        except (OSError, RuntimeError, ValueError):
            event_loop_logger.exception("event loop traceback watchdog failed")
        finally:
            faulthandler.cancel_dump_traceback_later()

    discord_task = asyncio.create_task(run_discord_dispatcher())
    maintenance_task = asyncio.create_task(maintain_sessions())
    artwork_prewarm_task = asyncio.create_task(prewarm_artwork())
    event_loop_task = asyncio.create_task(monitor_event_loop())
    event_loop_watchdog_task = asyncio.create_task(event_loop_traceback_watchdog())
    try:
        yield
    finally:
        for task in (
            discord_task,
            maintenance_task,
            artwork_prewarm_task,
            event_loop_task,
            event_loop_watchdog_task,
        ):
            task.cancel()
        for task in (
            discord_task,
            maintenance_task,
            artwork_prewarm_task,
            event_loop_task,
            event_loop_watchdog_task,
        ):
            with contextlib.suppress(asyncio.CancelledError):
                await task
        try:
            await run_control(Account.flush_session_activity)
        except Exception:
            request_logger.warning(
                "could not flush session activity during shutdown", exc_info=True
            )
        PlaybackManager.stop_all()
        await asyncio.to_thread(offline_runtime.stop)
        job_scheduler.stop()
        library_runtime.stop()
        stop_artwork_variants()
        await lumi_host.shutdown()
        asset_executor.shutdown()
        await wait_for_shutdown(5)
        shutdown_foreground()
        await hub.broadcast({"type": "system", "event": "shutdown"})
        await hub.shutdown()


app = DeploymentFastAPI(
    title="ZenStream API",
    description=OPENAPI_DESCRIPTION,
    version=__version__,
    lifespan=lifespan,
    docs_url=None,
    redoc_url="/api/redoc/",
    openapi_url="/api/openapi.json",
    openapi_tags=OPENAPI_TAGS,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=browser_origins(),
    allow_origin_regex=browser_origin_regex(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["TOKEN"],
)


@app.middleware("http")
async def request_timing(request, call_next):
    started = time.perf_counter()
    authorization = request.headers.get("authorization")
    auth_started = time.perf_counter()
    auth_ms = 0.0
    if authorization:
        from app.client_auth import bearer_token

        token = bearer_token(authorization)
        if token:
            request.state.authenticated = await run_auth(_authenticate_bearer, token)
            auth_ms = (time.perf_counter() - auth_started) * 1000
    response = await call_next(request)
    duration_ms = (time.perf_counter() - started) * 1000
    log = request_logger.warning if duration_ms >= 500 else request_logger.debug
    log(
        "request complete method=%s path=%s status=%s duration_ms=%.1f auth_ms=%.1f foreground_active=%s control_active=%s auth_active=%s foreground_metrics=%s sqlite_metrics=%s",
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
        auth_ms,
        active_requests(),
        active_control_work(),
        active_auth_work(),
        foreground_metrics(),
        _database_metrics(),
    )
    return response


app.include_router(client_router)
app.include_router(webhook_router)
app.include_router(offline_router)
app.include_router(bazarr_router)
app.include_router(calendar_router)
app.include_router(notification_router)
app.include_router(library_router)
app.include_router(application_router)
app.include_router(lumi_router)
app.include_router(documentation_router)

install_openapi(app)

web_root, assets_root = _static_roots()
if assets_root.is_dir():
    app.mount("/assets", StaticFiles(directory=assets_root), name="assets")
if (web_root / "_next").is_dir():
    app.mount("/_next", StaticFiles(directory=web_root / "_next"), name="next-assets")
if (web_root / "icons").is_dir():
    app.mount("/icons", StaticFiles(directory=web_root / "icons"), name="web-icons")
