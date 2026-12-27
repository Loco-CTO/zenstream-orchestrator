import asyncio
import contextlib
import math
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app import server_settings, setup
from app.client_auth import (
    DEV_CLIENT_SESSION_COOKIE,
    administrator_origin_allowed,
    cookie_secure,
    require_account,
    require_browser_account,
    require_browser_administrator,
    session_cookie_name,
    websocket_account,
)
from app.config import Config
from app.foreground import WorkerLaneOverloaded, run_auth, run_control, run_foreground
from app.intro_outro import IntroOutroStore
from app.jobs import AnalysisMaintenanceTimeout, scheduler
from app.logging_config import get_logger
from app.models import Invite
from app.models.account import Account
from app.models.admin import ADMIN_SESSION_COOKIE, LEGACY_ADMIN_SESSION_COOKIE, Admin
from app.models.playback_settings import PlaybackSettings
from app.models.playback_viewer import PlaybackViewerStore
from app.models.syncplay import (
    SYNCPLAY_PLAYBACK_RATES,
    StaleSyncplayState,
    SyncplayGroup,
    SyncplayMembershipConflict,
    change_playback_rate,
    pause,
    schedule,
)
from app.offline_asset_queue import OfflineAssetQueue
from app.offline_assets import OfflineAssets
from app.paths import PROJECT_ROOT
from app.playback import (
    LOW_AUDIO_PROFILE,
    ffmpeg_path,
    ffprobe_path,
    supported_audio_streaming_profiles,
    supported_video_streaming_profiles,
)
from app.storage_overview import StorageOverview, storage_overview
from app.trickplay import TrickplayExtractor
from app.video_streaming import ADAPTIVE_VIDEO_PROFILE
from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from version import __version__

from api.zenstream.client_routes import (
    _bounded_json_object,
    _clear_browser_session_cookies,
    _client_address,
    _enforce_rate_limit,
    _set_browser_session_cookies,
    catalog,
    notify_playback_viewer_command,
)
from api.zenstream.client_routes import (
    media as client_playback_media,
)
from api.zenstream.version import _main_version


def _list_admin_playback_sessions(user_id: str | None):
    return PlaybackViewerStore().list_sessions(user_id)


def _get_admin_playback_session(viewer_id: str):
    return PlaybackViewerStore().get_session(viewer_id)


def _issue_admin_playback_command(viewer_id: str, action: str):
    return PlaybackViewerStore().issue_command(viewer_id, action)


def _list_admin_devices(user_id: str | None):
    return PlaybackViewerStore().list_devices(user_id)


def _remove_admin_device(device_id: str):
    return PlaybackViewerStore().remove_device(device_id)


def _redact_syncplay_state(state: dict, user_id: str, participant: str) -> dict:
    """Return full state to members and a safe lobby projection to everyone else."""
    is_member = any(
        member.get("userId") == user_id and member.get("participantId") == participant
        for member in state.get("members", [])
    )
    if is_member:
        return state
    return {
        **state,
        "hostUserId": None,
        "itemId": None,
        "mediaSourceId": None,
        "mediaSourceRevision": None,
        "position": 0,
        "playing": False,
        "members": [
            {
                "role": member.get("role"),
                "watchingTogether": bool(member.get("watchingTogether")),
                "viewing": False,
                "loading": False,
            }
            for member in state.get("members", [])
        ],
    }


@dataclass
class _SocketClient:
    websocket: WebSocket
    identity: tuple[str, str]
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=128))
    pending: list[dict] = field(default_factory=list)
    initializing: bool = False
    sender: asyncio.Task | None = None


def _lifecycle_revisions(result, connected: bool) -> list[tuple[str, int]]:
    states = result[0] if connected and result else result or []
    revisions = []
    for entry in states:
        state = entry[1] if isinstance(entry, tuple) else entry
        if isinstance(state, dict):
            revisions.append((state["id"], state["revision"]))
    return revisions


class WebSocketHub:
    def __init__(self):
        self.clients: set[WebSocket] = set()
        self.identities: dict[WebSocket, tuple[str, str]] = {}
        self._connections: dict[WebSocket, _SocketClient] = {}
        self.disconnect_epochs: dict[tuple[str, str], int] = {}
        self._disconnect_tasks: dict[tuple[str, str], asyncio.Task] = {}
        self._epoch_tokens: dict[tuple[str, str], threading.Event] = {}
        self._lifecycle_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._lifecycle_tasks: dict[tuple[str, str], set[asyncio.Task]] = {}
        self._shutting_down = False
        self._queue_overflows = 0
        self.lock = asyncio.Lock()

    def _advance_epoch_locked(self, key: tuple[str, str]) -> int:
        previous = self._epoch_tokens.get(key)
        if previous is not None:
            previous.set()
        self._epoch_tokens[key] = threading.Event()
        epoch = self.disconnect_epochs.get(key, 0) + 1
        self.disconnect_epochs[key] = epoch
        return epoch

    def _forget_identity_locked(self, key: tuple[str, str]) -> None:
        if (
            key in self._disconnect_tasks
            or self._lifecycle_tasks.get(key)
            or any(
                connection.identity == key for connection in self._connections.values()
            )
        ):
            return
        token = self._epoch_tokens.pop(key, None)
        if token is not None:
            token.set()
        self.disconnect_epochs.pop(key, None)
        self._lifecycle_locks.pop(key, None)
        self._lifecycle_tasks.pop(key, None)

    def _lifecycle_token_locked(
        self, key: tuple[str, str], epoch: int, connected: bool
    ) -> threading.Event | None:
        if self._shutting_down:
            return None
        token = self._epoch_tokens.get(key)
        if token is None or token.is_set():
            return None
        if self.disconnect_epochs.get(key) != epoch:
            return None
        has_socket = any(
            connection.identity == key for connection in self._connections.values()
        )
        if has_socket != connected:
            return None
        return token

    async def _execute_lifecycle(
        self,
        key: tuple[str, str],
        user: str,
        participant: str,
        epoch: int,
        function,
        connected: bool,
        token: threading.Event,
        serial: asyncio.Lock,
    ):
        try:
            async with serial:
                if token.is_set():
                    return None
                result = await run_control(
                    function,
                    user,
                    participant,
                    guard=lambda: not token.is_set(),
                )
                outcome = "superseded" if token.is_set() else "settled"
                revisions = _lifecycle_revisions(result, connected)
                get_logger("syncplay").debug(
                    "socket lifecycle operation=%s participant=%s epoch=%s "
                    "outcome=%s revisions=%s",
                    function.__name__,
                    participant,
                    epoch,
                    outcome,
                    revisions,
                )
                return None if token.is_set() else result
        except WorkerLaneOverloaded:
            raise
        except Exception:
            get_logger("syncplay").exception(
                "socket lifecycle failed operation=%s participant=%s epoch=%s",
                function.__name__,
                participant,
                epoch,
            )
            raise
        finally:
            task = asyncio.current_task()
            async with self.lock:
                tasks = self._lifecycle_tasks.get(key)
                if tasks is not None:
                    tasks.discard(task)
                self._forget_identity_locked(key)

    async def run_lifecycle(
        self,
        user: str,
        participant: str,
        epoch: int,
        function,
        *,
        connected: bool = False,
    ):
        key = (user, participant)
        async with self.lock:
            token = self._lifecycle_token_locked(key, epoch, connected)
            if token is None:
                return None
            serial = self._lifecycle_locks.setdefault(key, asyncio.Lock())
            operation = asyncio.create_task(
                self._execute_lifecycle(
                    key,
                    user,
                    participant,
                    epoch,
                    function,
                    connected,
                    token,
                    serial,
                )
            )
            operation.add_done_callback(
                lambda done: None if done.cancelled() else done.exception()
            )
            self._lifecycle_tasks.setdefault(key, set()).add(operation)
        # The owner retains serialization until the synchronous worker settles,
        # even when the grace timer or socket handler awaiting it is cancelled.
        return await asyncio.shield(operation)

    async def connect(
        self,
        websocket: WebSocket,
        user: str,
        participant: str,
        *,
        initialize: bool = False,
    ):
        await websocket.accept()
        connection = _SocketClient(
            websocket=websocket,
            identity=(user, participant),
            initializing=initialize,
        )
        replaced: list[_SocketClient] = []
        stale_cleanup = None
        key = (user, participant)
        async with self.lock:
            stale_cleanup = self._disconnect_tasks.pop(key, None)
            replaced = [
                existing
                for existing in self._connections.values()
                if existing.identity == key and existing.websocket is not websocket
            ]
            # A participant ID identifies one logical client tab/device. Install
            # the replacement before removing the old socket so its delayed
            # disconnect cleanup cannot make the participant look offline.
            for existing in replaced:
                self.clients.discard(existing.websocket)
                self.identities.pop(existing.websocket, None)
                self._connections.pop(existing.websocket, None)
            self.clients.add(websocket)
            self.identities[websocket] = key
            self._connections[websocket] = connection
            epoch = self._advance_epoch_locked(key)
            connection.sender = asyncio.create_task(self._sender(connection))
        get_logger("syncplay").debug(
            "socket installed participant=%s epoch=%s", participant, epoch
        )
        if stale_cleanup is not None and not stale_cleanup.done():
            stale_cleanup.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stale_cleanup
        current = asyncio.current_task()
        for existing in replaced:
            sender = existing.sender
            if sender is not None and sender is not current:
                sender.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sender
            with contextlib.suppress(Exception):
                await existing.websocket.close(code=1000, reason="Replaced")
        return epoch

    async def _sender(self, connection: _SocketClient):
        websocket = connection.websocket
        try:
            while True:
                payload = await connection.queue.get()
                await websocket.send_json(payload)
        except Exception:
            await self.remove(websocket)

    def _enqueue_locked(self, connection: _SocketClient, payload: dict) -> bool:
        try:
            if connection.initializing:
                if len(connection.pending) >= connection.queue.maxsize:
                    raise asyncio.QueueFull
                connection.pending.append(payload)
            else:
                connection.queue.put_nowait(payload)
            return True
        except asyncio.QueueFull:
            self._queue_overflows += 1
            return False

    async def finish_initial(self, websocket: WebSocket, payload: dict) -> bool:
        overflow = False
        async with self.lock:
            connection = self._connections.get(websocket)
            if connection is None:
                return False
            try:
                connection.queue.put_nowait(payload)
                for pending in connection.pending:
                    connection.queue.put_nowait(pending)
            except asyncio.QueueFull:
                overflow = True
                self._queue_overflows += 1
            else:
                connection.pending.clear()
                connection.initializing = False
        if overflow:
            asyncio.create_task(self.remove(websocket))
            return False
        return True

    async def epoch(self, user: str, participant: str):
        async with self.lock:
            return self.disconnect_epochs.get((user, participant), 0)

    async def sockets_for(self, user: str, participant: str):
        async with self.lock:
            return tuple(
                socket
                for socket, identity in self.identities.items()
                if identity == (user, participant)
            )

    async def schedule_disconnect_cleanup(
        self, user: str, participant: str, epoch: int
    ) -> None:
        key = (user, participant)
        async with self.lock:
            if any(
                connection.identity == key for connection in self._connections.values()
            ):
                return
            previous = self._disconnect_tasks.get(key)
            if previous is not None and not previous.done():
                previous.cancel()
            task = asyncio.create_task(_disconnect_cleanup(user, participant, epoch))
            self._disconnect_tasks[key] = task

    async def finish_disconnect_cleanup(
        self, user: str, participant: str, epoch: int, task: asyncio.Task
    ) -> None:
        key = (user, participant)
        async with self.lock:
            if self._disconnect_tasks.get(key) is task:
                self._disconnect_tasks.pop(key, None)
            self._forget_identity_locked(key)

    async def shutdown(self) -> None:
        async with self.lock:
            self._shutting_down = True
            for token in self._epoch_tokens.values():
                token.set()
            operations = [
                task for tasks in self._lifecycle_tasks.values() for task in tasks
            ]
            tasks = list(self._disconnect_tasks.values())
            senders = [
                connection.sender
                for connection in self._connections.values()
                if connection.sender is not None
            ]
            self._disconnect_tasks.clear()
            self.clients.clear()
            self.identities.clear()
            self._connections.clear()
        for task in tasks + [sender for sender in senders if sender is not None]:
            if not task.done():
                task.cancel()
        if tasks or senders:
            await asyncio.gather(
                *(tasks + [sender for sender in senders if sender is not None]),
                return_exceptions=True,
            )
        if operations:
            _, pending = await asyncio.wait(operations, timeout=5)
            if pending:
                get_logger("syncplay").warning(
                    "socket lifecycle shutdown pending=%s", len(pending)
                )
        async with self.lock:
            for key in list(self._epoch_tokens):
                self._forget_identity_locked(key)

    async def remove(self, websocket: WebSocket):
        sender = None
        async with self.lock:
            self.clients.discard(websocket)
            identity = self.identities.pop(websocket, None)
            connection = self._connections.pop(websocket, None)
            if connection is not None:
                sender = connection.sender
            if identity and not any(
                value == identity for value in self.identities.values()
            ):
                self._advance_epoch_locked(identity)
            epoch = self.disconnect_epochs.get(identity, 0) if identity else None
        current = asyncio.current_task()
        if sender is not None and sender is not current:
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sender
        return identity, epoch

    async def send(self, websocket: WebSocket, payload: dict) -> bool:
        overflow = False
        async with self.lock:
            connection = self._connections.get(websocket)
            if connection is None:
                return False
            if not self._enqueue_locked(connection, payload):
                overflow = True
        if overflow:
            asyncio.create_task(self.remove(websocket))
            return False
        return True

    async def send_to_identity(self, user: str, participant: str, payload: dict):
        async with self.lock:
            sockets = tuple(
                socket
                for socket, connection in self._connections.items()
                if connection.identity == (user, participant)
            )
        for socket in sockets:
            await self.send(socket, payload)

    async def broadcast(
        self,
        message: dict,
        *,
        identity: tuple[str, str] | None = None,
        epoch: int | None = None,
    ):
        async with self.lock:
            if identity is not None and (
                self.disconnect_epochs.get(identity) != epoch
                or self._epoch_tokens.get(identity) is None
                or self._epoch_tokens[identity].is_set()
            ):
                return
            connections = tuple(self._connections.values())
            dead = []
            for connection in connections:
                payload = message
                if message.get("type") == "group" and isinstance(
                    message.get("group"), dict
                ):
                    payload = {
                        **message,
                        "group": _redact_syncplay_state(
                            message["group"], *connection.identity
                        ),
                    }
                if not self._enqueue_locked(connection, payload):
                    dead.append(connection.websocket)
        for client in dead:
            asyncio.create_task(self.remove(client))

    async def queue_metrics(self) -> dict[str, int]:
        async with self.lock:
            depths = [
                connection.queue.qsize() + len(connection.pending)
                for connection in self._connections.values()
            ]
            return {
                "clients": len(self._connections),
                "queued_messages": sum(depths),
                "max_queue_depth": max(depths, default=0),
                "queue_overflows": self._queue_overflows,
            }


hub = WebSocketHub()


async def _broadcast_group(state, *, identity=None, epoch=None):
    if state:
        await hub.broadcast(
            {"version": 1, "type": "group", "group": state},
            identity=identity,
            epoch=epoch,
        )


async def _run_disconnect_lifecycle(user, participant, epoch, function):
    retry_delay = 0.25
    retries = 0
    while True:
        try:
            result = await hub.run_lifecycle(user, participant, epoch, function)
        except WorkerLaneOverloaded:
            retries += 1
            if retries == 1:
                get_logger("syncplay").warning(
                    "socket lifecycle waiting for worker admission "
                    "operation=%s participant=%s epoch=%s",
                    function.__name__,
                    participant,
                    epoch,
                )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 2.0)
            continue
        if retries:
            get_logger("syncplay").debug(
                "socket lifecycle worker admission resumed "
                "operation=%s participant=%s epoch=%s retries=%s",
                function.__name__,
                participant,
                epoch,
                retries,
            )
        return result


async def _disconnect_cleanup(user, participant, epoch):
    task = asyncio.current_task()
    try:
        await asyncio.sleep(30)
        if await hub.epoch(user, participant) != epoch or await hub.sockets_for(
            user, participant
        ):
            return
        states = await _run_disconnect_lifecycle(
            user, participant, epoch, _mark_disconnected_sync
        )
        if states is None:
            return
        for state in states:
            await _broadcast_group(state, identity=(user, participant), epoch=epoch)

        await asyncio.sleep(270)
        if await hub.epoch(user, participant) != epoch or await hub.sockets_for(
            user, participant
        ):
            return
        states = await _run_disconnect_lifecycle(
            user, participant, epoch, _expire_disconnected_sync
        )
        if states is None:
            return
        for kind, state in states:
            if kind == "group":
                await _broadcast_group(state, identity=(user, participant), epoch=epoch)
            else:
                await hub.broadcast(
                    {
                        "version": 1,
                        "type": "group-ended",
                        "id": state["id"],
                        "revision": state["revision"],
                    },
                    identity=(user, participant),
                    epoch=epoch,
                )
    finally:
        if task is not None:
            await hub.finish_disconnect_cleanup(user, participant, epoch, task)


def _mark_disconnected_sync(user, participant, *, guard=lambda: True):
    states = []
    for group in SyncplayGroup.active_groups_for_user(user, participant):
        state = group.state()
        if state and state["hostUserId"] == user:
            state = group.mark_host_disconnected(guard=guard)
        elif state:
            state = group.mark_member_disconnected(user, participant, guard=guard)
        if state:
            states.append(state)
            get_logger("syncplay").debug(
                "socket disconnect participant=%s group=%s revision=%s",
                participant,
                state["id"],
                state["revision"],
            )
    return states


def _expire_disconnected_sync(user, participant, *, guard=lambda: True):
    results = []
    for group in SyncplayGroup.active_groups_for_user(user, participant):
        state = group.remove_disconnected_member(user, participant, guard=guard)
        if state and state["hostUserId"] != user:
            results.append(("group", state))
            continue
        state = group.expire_host_disconnect(guard=guard)
        if state:
            results.append(("ended", state))
    return results


def _static_roots():
    candidates = (
        PROJECT_ROOT / "web",
        PROJECT_ROOT / "orchestrator" / "web",
        PROJECT_ROOT / "frontend" / "out",
    )
    web = next(
        (candidate for candidate in candidates if candidate.is_dir()), candidates[0]
    )
    return web, PROJECT_ROOT / "assets"


def _header_error(message: str, status: int):
    raise HTTPException(status_code=status, detail=message)


def _user_headers(username: str | None, token: str | None):
    if not isinstance(username, str) or not isinstance(token, str):
        _header_error("Authentication required.", 403)
    return username.strip(), token


def _admin_headers(username: str | None, token: str | None):
    admin = Admin.from_token(token)
    if admin is None:
        raise HTTPException(401, "Invalid administrator credentials.")
    return admin.username, token


def _admin_request(
    request: Request, username: str | None = None, token: str | None = None
):
    account, token = require_browser_administrator(request)
    return account["username"], token


def _root_admin_request(
    request: Request, username: str | None = None, token: str | None = None
):
    account, token = require_browser_administrator(request, root=True)
    return account["username"], token


async def _admin_request_async(
    request: Request, username: str | None = None, token: str | None = None
):
    return await run_auth(_admin_request, request, username, token)


async def _root_admin_request_async(
    request: Request, username: str | None = None, token: str | None = None
):
    return await run_auth(_root_admin_request, request, username, token)


def _contained_static_file(root: Path, *parts: str) -> Path | None:
    resolved_root = root.resolve()
    try:
        candidate = resolved_root.joinpath(*parts).resolve()
        candidate.relative_to(resolved_root)
    except (OSError, RuntimeError, ValueError):
        return None
    return candidate if candidate.is_file() else None


def _static_path_is_contained(root: Path, path: str) -> bool:
    resolved_root = root.resolve()
    try:
        resolved_root.joinpath(path).resolve().relative_to(resolved_root)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _dashboard_files(path: str):
    """Resolve dashboard paths in the control lane before FileResponse runs."""
    if not _static_path_is_contained(web_root, path):
        raise HTTPException(404)
    requested = _contained_static_file(web_root, path)
    route = path.strip("/") or "login"
    page = _contained_static_file(web_root, "web", route, "index.html")
    fallback = _contained_static_file(web_root, "web", "login", "index.html")
    return requested, page, fallback


router = APIRouter()
MAX_SYNCPLAY_PARTICIPANT_LENGTH = 128
web_root, _assets_root = _static_roots()


@router.get("/")
async def root():
    return {"status": "ok"}


@router.get("/health/ready")
def health_ready():
    """Report readiness only after SQLite can successfully serve a read."""
    config = Config._instance
    if config is None:
        raise HTTPException(status_code=503, detail="Database unavailable.")
    try:
        config.database.execute("SELECT 1")
    except Exception:
        raise HTTPException(status_code=503, detail="Database unavailable.") from None
    return {"status": "ok"}


@router.get("/api/docs/", include_in_schema=False)
async def docs_alias():
    return RedirectResponse("/api/swagger/")


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    path = await run_control(_contained_static_file, web_root, "favicon.ico")
    if path is None:
        raise HTTPException(404)
    return FileResponse(path)


@router.head("/web/{path:path}", include_in_schema=False)
@router.get("/web/{path:path}", include_in_schema=False)
async def dashboard(request: Request, path: str = ""):
    # Keep legacy bookmarks and query parameters, including library and job IDs.
    route = path.strip("/")
    if route in {"login", "setup", "dashboard"} or route.startswith("dashboard/"):
        target = (
            route.removeprefix("dashboard").strip("/")
            if route.startswith("dashboard")
            else route
        )
        if all(
            part.isascii()
            and any(character.isalnum() for character in part)
            and all(character.isalnum() or character == "-" for character in part)
            for part in target.split("/")
            if part
        ):
            page = await run_control(
                _contained_static_file, web_root, "admin", target, "index.html"
            )
            if page is not None:
                location = "/admin/" + (target + "/" if target else "")
                return RedirectResponse(
                    location + ("?" + request.url.query if request.url.query else "")
                )
    requested, page, fallback = await run_control(_dashboard_files, path)
    if requested is not None:
        return FileResponse(requested)
    if page is not None:
        return FileResponse(page)
    if fallback is not None:
        return FileResponse(fallback)
    return JSONResponse(
        {"message": "Dashboard assets are not installed."}, status_code=503
    )


@router.get("/admin/setup", include_in_schema=False)
@router.get("/admin/setup/", include_in_schema=False)
async def setup_alias():
    page = await run_control(
        _contained_static_file, web_root, "admin", "setup", "index.html"
    )
    if page is not None:
        return FileResponse(page)
    return RedirectResponse("/web/setup/")


@router.head("/admin/{path:path}", include_in_schema=False)
@router.get("/admin/{path:path}", include_in_schema=False)
async def central_dashboard(path: str = ""):
    root = web_root / "admin"
    asset = await run_control(_contained_static_file, root, path)
    if asset is None:
        asset = await run_control(_contained_static_file, root, path, "index.html")
    if asset is None:
        raise HTTPException(404)
    return FileResponse(asset)


@router.get("/api/setup/status")
async def setup_status():
    result = await run_control(setup.status, Config().database)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/api/setup/claim")
async def claim_server(request: Request):
    if not administrator_origin_allowed(request):
        raise HTTPException(403, "Cross-site setup request rejected.")
    _enforce_rate_limit(request, "server-claim", 8)
    try:
        data = setup.Claim.model_validate(await _bounded_json_object(request))
        username = await run_auth(setup.claim, Config().database, data)
    except PermissionError:
        raise HTTPException(
            403,
            "Invalid or expired setup code. Restart the server for a new code if it expired.",
        ) from None
    except setup.SetupConflict as error:
        raise HTTPException(409, str(error)) from None
    except ValueError:
        raise HTTPException(
            400, "Check your setup code, username and password requirements."
        ) from None
    return await _admin_session(
        request, username, data.password.get_secret_value(), 200
    )


async def _setup_progress(request, username, token, step=None):
    username, _ = await _root_admin_request_async(request, username, token)
    try:
        return await run_control(setup.progress, Config().database, step, username)
    except setup.SetupConflict as error:
        raise HTTPException(409, str(error)) from None


@router.get("/api/admin/setup")
async def read_setup(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    return await _setup_progress(request, Username, TOKEN)


@router.patch("/api/admin/setup")
async def update_setup(
    request: Request,
    change: setup.Progress,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    return await _setup_progress(request, Username, TOKEN, change.step)


@router.post("/api/admin/setup/complete")
async def complete_setup(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    return await _setup_progress(request, Username, TOKEN, "complete")


@router.post("/api/admin/login")
async def admin_login(
    request: Request,
    Username: str | None = Header(None),
    Password: str | None = Header(None),
    Legacy_Username: bool = Header(False),
):
    if not administrator_origin_allowed(request):
        raise HTTPException(403, "Cross-site administrator request rejected.")
    if Username is not None or Password is not None:
        username, password = _user_headers(Username, Password)
    else:
        data = await _bounded_json_object(request)
        username, password = _user_headers(data.get("username"), data.get("password"))
        Legacy_Username = data.get("legacyUsername") is True
    _enforce_rate_limit(request, "administrator-login", 30)
    return await _admin_session(request, username, password, 202, Legacy_Username)


async def _admin_session(request, username, password, status, legacy_username=False):
    authenticated = await run_auth(
        Admin(username).login_session,
        password,
        legacy_username=legacy_username,
        ip_address=_client_address(request),
        browser=True,
    )
    if not authenticated:
        raise HTTPException(403, "Invalid administrator credentials.")
    account, session = authenticated
    response = JSONResponse(
        {"username": account["username"]},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )
    _set_browser_session_cookies(response, request, session)
    _expire_legacy_admin_cookies(response)
    return response


def _expire_legacy_admin_cookies(response):
    response.delete_cookie(
        ADMIN_SESSION_COOKIE, secure=True, httponly=True, samesite="strict", path="/"
    )
    response.delete_cookie(
        LEGACY_ADMIN_SESSION_COOKIE, httponly=True, samesite="strict", path="/"
    )


@router.post("/api/admin/logout", status_code=204)
async def admin_logout(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    _, token = await run_auth(require_browser_account, request)
    await run_control(Account().revoke, token)
    response = Response(status_code=204)
    _clear_browser_session_cookies(response, request)
    _expire_legacy_admin_cookies(response)
    return response


@router.get("/api/admin/profile")
async def admin_profile(
    request: Request = None,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    username, _ = (
        await _admin_request_async(request, Username, TOKEN)
        if request is not None
        else await run_auth(_admin_headers, Username, TOKEN)
    )
    profile = await run_control(Admin(username).profile)
    if not profile:
        raise HTTPException(404, "Administrator account not found.")
    return profile


@router.patch("/api/admin/profile")
async def admin_update_profile(
    request: Request = None,
    New_Username: str | None = Header(None),
    New_Password: str | None = Header(None),
    Current_Password: str | None = Header(None),
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    username, token = (
        await _admin_request_async(request, Username, TOKEN)
        if request is not None
        else await run_auth(_admin_headers, Username, TOKEN)
    )
    try:
        if request is not None:
            _enforce_rate_limit(request, "administrator-reauthentication", 15)
            data = await _bounded_json_object(request, allow_empty=True)
            New_Username = data.get("username", New_Username)
            New_Password = data.get("password", New_Password)
            Current_Password = data.get("currentPassword", Current_Password)
        if any(
            value is not None and not isinstance(value, str)
            for value in (New_Username, New_Password, Current_Password)
        ):
            raise ValueError("Username and passwords must be text.")
        result = await run_auth(
            Admin(username).update_profile,
            New_Username,
            New_Password,
            token,
            Current_Password,
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return {"username": result["username"]}


@router.get("/api/admin/downloads")
async def download_preparations(
    request: Request,
    offset: int = Query(0, ge=0),
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _root_admin_request_async(request, Username, TOKEN)
    result = await run_control(OfflineAssetQueue(Config().database).overview, offset)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/api/admin/downloads/{asset_id}/retry")
async def retry_download(
    request: Request,
    asset_id: str,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _root_admin_request_async(request, Username, TOKEN)
    return await run_control(
        OfflineAssetQueue(Config().database).retry_failed, asset_id
    )


@router.get("/api/admin/storage", response_model=StorageOverview)
async def admin_storage(
    request: Request,
    response: Response,
    refresh: bool = Query(
        False,
        description="Refresh managed storage and volume capacity in the background.",
    ),
    includePending: bool = Query(
        False,
        description="Return indexed media and available results while measurement runs.",
    ),
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    headers = {"Cache-Control": "no-store"}
    try:
        overview = await storage_overview(refresh)
    except Exception as error:
        get_logger("storage").exception("could not read indexed storage")
        raise HTTPException(
            503, "Storage usage could not be measured.", headers=headers
        ) from error
    if not includePending:
        if overview.cacheStatus in {"pending", "delayed"}:
            return Response(status_code=202, headers={**headers, "Retry-After": "2"})
        if overview.cacheStatus == "failed" and overview.cacheMeasuredAt is None:
            raise HTTPException(
                503, "Storage usage could not be measured.", headers=headers
            )
    response.headers.update(headers)
    return overview


@router.get("/api/admin/overview")
async def admin_overview(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)

    def overview():
        db = Config().database
        counts = db.execute(
            "SELECT COUNT(*), SUM(CASE WHEN COALESCE(disabled, 0) = 0 THEN 1 ELSE 0 END), SUM(CASE WHEN COALESCE(disabled, 0) = 1 THEN 1 ELSE 0 END) FROM users"
        )[0]
        active_invites = sum(
            1 for invite in Invite().list() if invite["status"] == "active"
        )
        return {
            "users": counts[0] or 0,
            "active_users": counts[1] or 0,
            "disabled_users": counts[2] or 0,
            "administrators": db.execute(
                "SELECT COUNT(*) FROM users WHERE disabled=0 AND role IN ('admin','root')"
            )[0][0],
            "pending_invites": active_invites,
        }

    return await run_control(overview)


@router.get("/api/admin/sessions")
async def admin_playback_sessions(
    request: Request,
    userId: str | None = Query(None),
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    return await run_control(_list_admin_playback_sessions, userId)


@router.get("/api/admin/sessions/{viewer_id}")
async def admin_playback_session_detail(
    viewer_id: str,
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    value = await run_control(_get_admin_playback_session, viewer_id)
    if not value:
        raise HTTPException(404, "Playback session not found.")
    return value


@router.post("/api/admin/sessions/{viewer_id}/command")
async def admin_playback_session_command(
    viewer_id: str,
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    data = await _bounded_json_object(request)
    try:
        value = await run_control(
            _issue_admin_playback_command,
            viewer_id,
            str(data.get("action") or "").strip().lower(),
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    if not value:
        raise HTTPException(404, "Playback session is no longer active.")
    notify_playback_viewer_command(viewer_id)
    return value


@router.get("/api/admin/devices")
async def admin_devices(
    request: Request,
    userId: str | None = Query(None),
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    return await run_control(_list_admin_devices, userId)


@router.delete("/api/admin/devices/{device_id}")
async def admin_remove_device(
    device_id: str,
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    try:
        result = await run_control(_remove_admin_device, device_id)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    for user_id, worker_id in result.get("workers", []):
        try:
            await run_control(client_playback_media.cancel_session, user_id, worker_id)
        except Exception:
            # Device removal remains successful even if a worker has already
            # expired; the playback cleanup loop will reap that state.
            pass
    return {"deviceId": device_id, "removed": True}


@router.get("/api/admin/playback/settings")
async def admin_playback_settings(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    return await run_control(PlaybackSettings().get)


@router.put("/api/admin/playback/settings")
async def update_admin_playback_settings(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    data = await request.json()
    current = await run_control(PlaybackSettings().get)
    width = data.get("trickplayFrameWidth", current["trickplayFrameWidth"])
    height = data.get("trickplayFrameHeight")
    if height is None:
        try:
            height = int(width) * 9 // 16
        except (TypeError, ValueError):
            height = current["trickplayFrameHeight"]
    try:
        values = await run_control(
            PlaybackSettings().set,
            data.get("maxTranscodes", current["maxTranscodes"]),
            data.get("maxTranscodesPerUser", current["maxTranscodesPerUser"]),
            width,
            height,
            data.get("trickplayIntervalSeconds", current["trickplayIntervalSeconds"]),
            data.get("trickplayWorkers", current["trickplayWorkers"]),
            data.get("trickplayFfmpegThreads", current["trickplayFfmpegThreads"]),
        )
        return values
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/admin/intro-outro/settings")
async def admin_intro_outro_settings(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)

    def settings():
        store = IntroOutroStore()
        definition = scheduler.store.by_key("intro_outro_detect")
        return {**store.settings(), "task": definition}

    return await run_control(settings)


@router.put("/api/admin/intro-outro/settings")
async def update_admin_intro_outro_settings(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    data = await request.json()
    try:

        def update():
            settings = IntroOutroStore().update_settings(data)
            scheduler.enqueue_intro_outro_detection()
            return settings

        settings = await run_control(update)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return settings


@router.post("/api/admin/intro-outro/clear")
async def clear_admin_intro_outro_segments(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    data = await _bounded_json_object(request, allow_empty=True)
    try:

        def clear():
            return scheduler.run_analysis_maintenance(
                "intro_outro_detect",
                lambda: IntroOutroStore().clear_data(
                    data.get("libraryId"), data.get("dataType", "segments")
                ),
            )

        result = await run_control(clear)
    except AnalysisMaintenanceTimeout as error:
        raise HTTPException(409, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(400, str(error)) from error
    if not data:
        return {"removedSegments": result["removedSegments"]}
    return result


@router.post("/api/admin/trickplay/clear")
async def clear_admin_trickplay(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    data = await _bounded_json_object(request)
    try:

        def clear():
            return scheduler.run_analysis_maintenance(
                "trickplay_extract",
                lambda: TrickplayExtractor().clear_data(data.get("libraryId")),
            )

        return await run_control(clear)
    except AnalysisMaintenanceTimeout as error:
        raise HTTPException(409, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/admin/accounts")
async def admin_accounts(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    username, _ = await _admin_request_async(request, Username, TOKEN)
    return await run_control(Admin(username).list_accounts)


@router.post("/api/admin/accounts/consolidation-preview")
async def preview_legacy_consolidation(request: Request):
    actor, token = await run_auth(require_browser_administrator, request, root=True)
    _enforce_rate_limit(request, "administrator-reauthentication", 15)
    data = await _bounded_json_object(request)
    values = (
        data.get("currentPassword"),
        data.get("targetUsername"),
        data.get("targetPassword"),
    )
    if not all(isinstance(value, str) and value for value in values):
        raise HTTPException(400, "Enter the destination username and both passwords.")
    try:
        preview = await run_auth(
            Account().preview_legacy_consolidation, actor["id"], *values, token
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return JSONResponse(preview, headers={"Cache-Control": "no-store"})


@router.post("/api/admin/accounts/consolidation-preparations")
async def prepare_legacy_consolidation(request: Request):
    actor, token = await run_auth(require_browser_administrator, request, root=True)
    _enforce_rate_limit(request, "administrator-reauthentication", 15)
    data = await _bounded_json_object(request)
    values = (
        data.get("currentPassword"),
        data.get("targetUsername"),
        data.get("targetPassword"),
        data.get("requestId"),
    )
    if not all(isinstance(value, str) and value for value in values):
        raise HTTPException(
            400, "Enter the destination username, both passwords and a request ID."
        )
    try:
        result = await run_auth(
            Account().prepare_legacy_consolidation, actor["id"], *values, token
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/api/admin/accounts/consolidation-preparations/{operation_id}/cancel")
async def cancel_legacy_consolidation(operation_id: str, request: Request):
    actor, token = await run_auth(require_browser_administrator, request, root=True)
    _enforce_rate_limit(request, "administrator-reauthentication", 15)
    data = await _bounded_json_object(request)
    password = data.get("currentPassword")
    if not isinstance(password, str) or not password:
        raise HTTPException(400, "Enter the current password.")
    try:
        result = await run_auth(
            Account().cancel_legacy_consolidation,
            actor["id"],
            password,
            operation_id,
            token,
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except KeyError as error:
        raise HTTPException(404, "Preparation not found.") from error
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/api/admin/accounts/transfer-legacy-role")
async def transfer_legacy_administrator(request: Request):
    actor, _ = await run_auth(require_browser_administrator, request, root=True)
    _enforce_rate_limit(request, "administrator-reauthentication", 15)
    data = await _bounded_json_object(request)
    current_password = data.get("currentPassword")
    target_username = data.get("targetUsername")
    target_password = data.get("targetPassword")
    if not all(
        isinstance(value, str) and value
        for value in (current_password, target_username, target_password)
    ):
        raise HTTPException(400, "Enter the destination username and both passwords.")
    try:
        username = await run_auth(
            Account().transfer_legacy_root,
            actor["id"],
            current_password,
            target_username,
            target_password,
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    response = JSONResponse(
        {"username": username}, headers={"Cache-Control": "no-store"}
    )
    _clear_browser_session_cookies(response, request)
    return response


@router.post("/api/admin/accounts", status_code=201)
async def admin_create_account(
    request: Request,
    Target_Username: str | None = Header(None),
    New_Password: str | None = Header(None),
    Current_Password: str | None = Header(None),
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    username, _ = await _root_admin_request_async(request, Username, TOKEN)
    data = await _bounded_json_object(request, allow_empty=True)
    Target_Username = data.get("username", Target_Username)
    New_Password = data.get("password", New_Password)
    Current_Password = data.get("currentPassword", Current_Password)
    if any(
        value is not None and not isinstance(value, str)
        for value in (Target_Username, New_Password, Current_Password)
    ):
        raise HTTPException(400, "Username and passwords must be text.")
    if not Target_Username or not New_Password or len(New_Password) < 8:
        raise HTTPException(400, "Invalid or duplicate administrator account.")
    _enforce_rate_limit(request, "administrator-reauthentication", 15)
    try:
        accepted = await run_auth(
            Admin(username).create, Target_Username, New_Password, Current_Password
        )
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    if not accepted:
        raise HTTPException(400, "Invalid or duplicate administrator account.")


@router.patch("/api/admin/accounts/{target_username}")
async def admin_set_account_disabled(
    target_username: str,
    disabled: bool,
    request: Request,
    Current_Password: str | None = Header(None),
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    actor, _ = await run_auth(require_browser_administrator, request, root=True)
    profile = await run_control(Admin(target_username.strip()).profile)
    if not profile:
        raise HTTPException(404, "Administrator account not found.")
    data = await _bounded_json_object(request, allow_empty=True)
    Current_Password = data.get("currentPassword", Current_Password)
    if Current_Password is not None and not isinstance(Current_Password, str):
        raise HTTPException(400, "Current password must be text.")
    _enforce_rate_limit(request, "administrator-reauthentication", 15)
    try:
        await run_auth(
            Account().set_disabled,
            profile["id"],
            disabled,
            actor_id=actor["id"],
            current_password=Current_Password,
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
        raise HTTPException(404, "Administrator account not found.") from error
    return {**profile, "disabled": disabled}


@router.post("/api/admin/invites", status_code=201)
async def admin_create_invite(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    data = await _bounded_json_object(request)
    try:
        max_uses = data.get("maxUses", 1)
        expires_in_seconds = data.get("expiresInSeconds", 7 * 24 * 60 * 60)
        if max_uses is not None:
            max_uses = int(max_uses)
        if expires_in_seconds is not None:
            expires_in_seconds = int(expires_in_seconds)
        return await run_control(
            Invite().create,
            library_ids=data.get("libraryIds") or [],
            max_uses=max_uses,
            expires_in_seconds=expires_in_seconds,
        )
    except (TypeError, ValueError) as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/admin/invites")
async def admin_list_invites(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    return {"invites": await run_control(Invite().list)}


@router.delete("/api/admin/invites/{invite_id}", status_code=204)
async def admin_delete_invite(
    invite_id: str,
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    await _admin_request_async(request, Username, TOKEN)
    if not await run_control(Invite().delete, invite_id):
        raise HTTPException(404, "Invite not found.")
    return Response(status_code=204)


@router.get("/api/user/check_invite")
async def check_invite(
    invite: str | None = Query(None),
    url: str | None = Header(None),
):
    token = invite if isinstance(invite, str) else url
    if not isinstance(token, str) or not await run_control(
        Invite().validate, token.strip()
    ):
        raise HTTPException(403, "Invalid invite.")
    return JSONResponse({"valid": True}, status_code=200)


@router.get("/api/version")
async def version():
    return {"version": __version__, "main": await run_control(_main_version)}


@router.get("/api/config/public-web-url")
async def public_web_url():
    return {"publicWebUrl": server_settings.current("publicWebUrl")}


@router.get("/api/config")
async def mobile_config():
    ffmpeg, ffprobe = await run_control(lambda: (ffmpeg_path(), ffprobe_path()))
    main_version = await run_control(_main_version)

    def streaming_profiles():
        executable = ffmpeg if ffprobe else None
        return (
            supported_audio_streaming_profiles(executable),
            supported_video_streaming_profiles(executable),
        )

    audio_profiles, video_profiles = await run_control(streaming_profiles)
    return {
        "apiVersion": 2,
        "catalog": True,
        "playback": bool(ffmpeg and ffprobe),
        "audioStreamingProfiles": [
            profile for profile in audio_profiles if profile != LOW_AUDIO_PROFILE
        ],
        "videoStreamingProfiles": [
            profile for profile in video_profiles if profile != ADAPTIVE_VIDEO_PROFILE
        ],
        "mobileStreamingProfiles": [
            profile
            for profile in (LOW_AUDIO_PROFILE, ADAPTIVE_VIDEO_PROFILE)
            if profile in audio_profiles or profile in video_profiles
        ],
        "version": __version__,
        "main": main_version,
    }


@router.post("/api/user/register", status_code=201)
async def register_client(request: Request):
    _enforce_rate_limit(request, "register", 5)
    data = await _bounded_json_object(request)
    invite_id = str(data.get("invite") or request.headers.get("url") or "").strip()
    username = str(
        data.get("username") or request.headers.get("username") or ""
    ).strip()
    password = str(data.get("password") or request.headers.get("password") or "")
    try:
        result = await run_auth(Invite().register, invite_id, username, password)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    response = JSONResponse({"user": result["user"]}, status_code=201)
    response.set_cookie(
        session_cookie_name(request),
        result["sessionToken"],
        max_age=7 * 24 * 60 * 60,
        secure=cookie_secure(request),
        httponly=True,
        samesite="strict",
        path="/",
    )
    response.delete_cookie(
        DEV_CLIENT_SESSION_COOKIE,
        secure=False,
        httponly=True,
        samesite="strict",
        path="/",
    )
    return response


def _sync_identity(request: Request):
    account, _ = require_account(request)
    participant = request.headers.get("x-zenstream-participant")
    if (
        not participant
        or len(participant) > MAX_SYNCPLAY_PARTICIPANT_LENGTH
        or any(ord(character) < 32 for character in participant)
    ):
        raise HTTPException(401, "Authentication required.")
    return account["id"], participant, account["username"]


async def _sync_identity_async(request: Request):
    return await run_auth(_sync_identity, request)


def _syncplay_create_sync(user: str, participant: str, username: str):
    return SyncplayGroup.create(user, participant, username).state()


def _syncplay_group_snapshot_sync(group_id: str, user: str, participant: str):
    group = SyncplayGroup(group_id)
    state = group.state()
    return group, state, bool(state and group.member(user, participant))


def _syncplay_socket_initial_sync(user: str, participant: str, *, guard=lambda: True):
    changed = []
    for group in SyncplayGroup.active_groups_for_user(user, participant):
        state = group.state()
        if not state:
            continue
        if state["hostUserId"] == user:
            if state["hostDisconnectedAt"] is None:
                continue
            state = group.clear_host_disconnected(guard=guard)
        else:
            state = group.clear_member_disconnected(user, participant, guard=guard)
        if state:
            changed.append(state)
    states = SyncplayGroup.states()
    return changed, [
        _redact_syncplay_state(state, user, participant) for state in states
    ]


@router.get("/api/syncplay/groups")
async def syncplay_groups(
    request: Request,
):
    user_id, participant, _ = await _sync_identity_async(request)
    states = await run_control(SyncplayGroup.states)
    return {
        "groups": [
            _redact_syncplay_state(state, user_id, participant) for state in states
        ]
    }


@router.post("/api/syncplay/groups")
async def syncplay_create(request: Request):
    user, participant, username = await _sync_identity_async(request)
    try:
        state = await run_control(_syncplay_create_sync, user, participant, username)
    except SyncplayMembershipConflict:
        raise HTTPException(409, "You already belong to an active Syncplay group.")
    await hub.broadcast({"version": 1, "type": "group", "group": state})
    return JSONResponse(state, status_code=201)


@router.get("/api/syncplay/groups/{group_id}")
async def syncplay_group(group_id: str, request: Request):
    user, participant, _ = await _sync_identity_async(request)
    group, state, is_member = await run_control(
        _syncplay_group_snapshot_sync, group_id, user, participant
    )
    if not state:
        raise HTTPException(404, "Group not found.")
    if not is_member:
        raise HTTPException(403, "Join this group first.")
    return state


async def _sync_group_context(group_id: str, request: Request):
    user, participant, _ = await _sync_identity_async(request)
    group, state, is_member = await run_control(
        _syncplay_group_snapshot_sync, group_id, user, participant
    )
    if not state:
        raise HTTPException(404, "Group not found.")
    if not is_member:
        raise HTTPException(403, "Join this group first.")
    return (
        user,
        participant,
        group,
        await request.json()
        if request.headers.get("content-length", "0") != "0"
        else {},
    )


@router.post("/api/syncplay/groups/{group_id}/join")
async def syncplay_join(group_id: str, request: Request):
    user, participant, username = await _sync_identity_async(request)
    group = await run_control(SyncplayGroup, group_id)
    if not await run_control(group.state):
        raise HTTPException(404, "Group not found.")
    data = (
        await request.json()
        if request.headers.get("content-length", "0") != "0"
        else {}
    )
    replaced = []
    try:

        def apply(cursor, state):
            cursor.execute(
                "SELECT 1 FROM syncplay_members m JOIN syncplay_groups g ON g.id=m.group_id WHERE m.user_id=? AND g.ended=0 AND m.group_id<>? LIMIT 1",
                (user, group_id),
            )
            if cursor.fetchone():
                raise SyncplayMembershipConflict
            cursor.execute(
                "SELECT participant_id FROM syncplay_members WHERE group_id=? AND user_id=? AND participant_id<>?",
                (group_id, user, participant),
            )
            replaced.extend(row[0] for row in cursor.fetchall())
            cursor.execute(
                "DELETE FROM syncplay_members WHERE group_id=? AND user_id=? AND participant_id<>?",
                (group_id, user, participant),
            )
            cursor.execute(
                "UPDATE syncplay_members SET username=? WHERE group_id=? AND user_id=? AND participant_id=?",
                (username, group_id, user, participant),
            )
            cursor.execute(
                "INSERT OR IGNORE INTO syncplay_members (group_id,user_id,participant_id,username) VALUES (?,?,?,?)",
                (
                    group_id,
                    user,
                    participant,
                    username,
                ),
            )
            group.transition(cursor, state)

        state = await run_control(
            group.mutate,
            user,
            data.get("expectedRevision"),
            data.get("operationId"),
            apply,
        )
    except SyncplayMembershipConflict:
        raise HTTPException(409, "You must leave your current Syncplay group first.")
    await hub.broadcast({"version": 1, "type": "group", "group": state})
    for old_participant in replaced:
        await hub.send_to_identity(
            user,
            old_participant,
            {
                "version": 1,
                "type": "participant-replaced",
                "id": group_id,
                "revision": state["revision"],
            },
        )
    return state


@router.delete("/api/syncplay/groups/{group_id}")
async def syncplay_leave(group_id: str, request: Request):
    user, participant, group, data = await _sync_group_context(group_id, request)

    def apply(cursor, state):
        if state["hostUserId"] == user:
            group.transition(
                cursor,
                state,
                timeline=True,
                ended=1,
                playing=0,
                resume=0,
                playback_state="paused",
                effective_at=0,
                host_disconnected_at=None,
            )
        else:
            cursor.execute(
                "DELETE FROM syncplay_members WHERE group_id=? AND user_id=? AND participant_id=?",
                (group_id, user, participant),
            )
            group.transition(cursor, state)

    state = await run_control(
        group.mutate,
        user,
        data.get("expectedRevision"),
        data.get("operationId"),
        apply,
    )
    await hub.broadcast(
        {
            "version": 1,
            "type": "group-ended" if state["ended"] else "group",
            "id": group_id,
            "revision": state["revision"],
            "group": state,
        }
    )
    return Response(status_code=204)


@router.patch("/api/syncplay/groups/{group_id}")
async def syncplay_settings(group_id: str, request: Request):
    user, participant, group, data = await _sync_group_context(group_id, request)
    value = data.get("allowViewerControls")
    if not isinstance(value, bool):
        raise HTTPException(400, "allowViewerControls must be boolean.")

    def apply(cursor, state):
        if state["hostUserId"] != user:
            raise PermissionError
        group.transition(cursor, state, allow_controls=int(value))

    try:
        state = await run_control(
            group.mutate,
            user,
            data.get("expectedRevision"),
            data.get("operationId"),
            apply,
        )
    except PermissionError:
        raise HTTPException(403, "Only the host can change settings.")
    await hub.broadcast({"version": 1, "type": "group", "group": state})
    return state


@router.delete("/api/syncplay/groups/{group_id}/members/{member_id}")
async def syncplay_remove_member(group_id: str, member_id: str, request: Request):
    user, participant, group, data = await _sync_group_context(group_id, request)

    def apply(cursor, state):
        if state["hostUserId"] != user:
            raise PermissionError
        if member_id == user:
            raise ValueError
        cursor.execute(
            "DELETE FROM syncplay_members WHERE group_id=? AND user_id=?",
            (group_id, member_id),
        )
        group.reconcile_readiness(cursor, state, member_changed=cursor.rowcount > 0)

    try:
        state = await run_control(
            group.mutate,
            user,
            data.get("expectedRevision"),
            data.get("operationId"),
            apply,
        )
    except PermissionError:
        raise HTTPException(403, "Only the host can remove members.")
    except ValueError:
        raise HTTPException(400, "The host cannot remove themselves.")
    await hub.broadcast({"version": 1, "type": "group", "group": state})
    return state


def _syncplay_media_source(user: str, item: str) -> tuple[str | None, str | None]:
    """Bind a room to a known timeline only when the catalog has one video source."""
    assets = OfflineAssets(catalog)
    try:
        assets.catalog.require_entity(user, item)
        rows = assets.db.read_execute(
            "SELECT id,video_codec FROM media_sources WHERE entity_id=? LIMIT 2",
            (item,),
        )
        if len(rows) == 1 and rows[0][1]:
            source = assets.source(user, item, rows[0][0])
            return source["id"], source["revision"]
    except (HTTPException, OSError):
        return None, None
    return None, None


@router.post("/api/syncplay/groups/{group_id}/command")
async def syncplay_command(group_id: str, request: Request):
    user, participant, group, data = await _sync_group_context(group_id, request)
    position, action = data.get("position"), data.get("action")
    if action not in ("media", "play", "pause", "seek", "speed"):
        raise HTTPException(400, "Invalid playback command.")
    rate = data.get("playbackRate")
    if action == "speed":
        if type(rate) not in (int, float) or rate not in SYNCPLAY_PLAYBACK_RATES:
            raise HTTPException(400, "Invalid playback rate.")
    elif (
        not isinstance(position, (int, float))
        or not math.isfinite(position)
        or position < 0
    ):
        raise HTTPException(400, "Invalid playback position.")
    source_id = source_revision = None
    if action == "media" and isinstance(data.get("itemId"), str):
        # Keep the room usable if this optional timeline check cannot run.
        with contextlib.suppress(WorkerLaneOverloaded):
            source_id, source_revision = await run_foreground(
                _syncplay_media_source, user, data["itemId"]
            )

    def apply(cursor, state):
        if user != state["hostUserId"] and not state["allowViewerControls"]:
            raise PermissionError
        item = data.get("itemId", state["itemId"])
        if action == "media":
            if not isinstance(item, str):
                raise ValueError
            generation = state["mediaGeneration"] + 1
            cursor.execute(
                "UPDATE syncplay_members SET watching_together=1 WHERE group_id=? AND participant_id=?",
                (group_id, participant),
            )
            cursor.execute(
                "UPDATE syncplay_members SET loading=CASE WHEN watching_together=1 AND (viewing=1 OR loading=1) THEN 1 ELSE 0 END,ready_generation=-1,presence_sequence=0 WHERE group_id=?",
                (group_id,),
            )
            group.transition(
                cursor,
                state,
                timeline=True,
                item_id=item,
                media_source_id=source_id,
                media_source_revision=source_revision,
                position=float(position),
                playing=0,
                resume=1,
                media_generation=generation,
                anchor_position=float(position),
                anchor_time=time.time(),
                effective_at=0,
                playback_state="paused",
                pause_reason="readiness",
            )
            return
        if "itemId" in data and item != state["itemId"]:
            raise StaleSyncplayState(state)
        if action == "speed":
            if state["itemId"] is None:
                raise ValueError
            change_playback_rate(group, cursor, state, rate)
            return
        if action == "seek":
            cursor.execute(
                "UPDATE syncplay_members SET loading=CASE WHEN watching_together=1 AND (viewing=1 OR loading=1) THEN 1 ELSE 0 END,ready_generation=-1 WHERE group_id=?",
                (group_id,),
            )
            group.transition(
                cursor,
                state,
                timeline=True,
                position=float(position),
                playing=0,
                resume=1
                if bool(
                    data.get(
                        "playing",
                        state["playing"]
                        or state["resumeWhenReady"]
                        or state["playbackState"] == "playing",
                    )
                )
                else 0,
                anchor_position=float(position),
                anchor_time=time.time(),
                effective_at=0,
                playback_state="paused",
                pause_reason="seek",
            )
            return
        requested = bool(data.get("playing", state["playing"]))
        if action == "play":
            requested = True
        elif action == "pause":
            requested = False
        waiting = group.waiting_for_members(cursor, state["mediaGeneration"])
        if requested and not waiting:
            schedule(group, cursor, state, float(position))
        elif requested:
            group.transition(
                cursor,
                state,
                timeline=True,
                position=float(position),
                playing=0,
                resume=1,
                anchor_position=float(position),
                anchor_time=time.time(),
                effective_at=0,
                playback_state="paused",
                pause_reason="readiness",
            )
        else:
            pause(group, cursor, state, "command")

    try:
        state = await run_control(
            group.mutate,
            user,
            data.get("expectedRevision"),
            data.get("operationId"),
            apply,
        )
    except PermissionError:
        raise HTTPException(403, "Only the host can control playback.")
    except ValueError:
        raise HTTPException(400, "A media item is required.")
    except StaleSyncplayState as error:
        raise HTTPException(
            409,
            detail={"message": "Playback state is out of date.", "group": error.state},
        )
    await hub.broadcast({"version": 1, "type": "group", "group": state})
    return state


@router.post("/api/syncplay/groups/{group_id}/presence")
async def syncplay_presence(group_id: str, request: Request):
    user, participant, group, data = await _sync_group_context(group_id, request)
    generation = data.get("mediaGeneration")
    timeline_revision = data.get("timelineRevision")
    sequence = data.get("presenceSequence")
    pause_room = data.get("pauseRoom", False)
    if (
        not isinstance(generation, int)
        or not isinstance(timeline_revision, int)
        or not isinstance(sequence, int)
    ):
        raise HTTPException(
            400,
            "mediaGeneration, timelineRevision, and presenceSequence are required.",
        )
    if not isinstance(pause_room, bool):
        raise HTTPException(400, "pauseRoom must be boolean.")

    changed = False

    def apply(cursor, state):
        nonlocal changed
        # A presence request can spend longer in the network than the seek or
        # playback transition that superseded it. Media generation protects
        # item changes; timeline revision protects seeks and play/pause changes
        # within the same item.
        changed = group.apply_presence(
            cursor,
            state,
            user,
            participant,
            generation,
            timeline_revision,
            sequence,
            bool(data.get("viewing")),
            bool(data.get("loading")),
            pause_room,
        )

    state = await run_control(group.mutate, user, None, data.get("operationId"), apply)
    if changed:
        await hub.broadcast({"version": 1, "type": "group", "group": state})
    return state


@router.post("/api/syncplay/groups/{group_id}/participation")
async def syncplay_participation(group_id: str, request: Request):
    user, participant, group, data = await _sync_group_context(group_id, request)
    watching = data.get("watchingTogether")
    if not isinstance(watching, bool):
        raise HTTPException(400, "watchingTogether must be boolean.")
    try:
        state = await run_control(
            group.set_participation,
            user,
            participant,
            watching,
            data.get("operationId"),
        )
    except StaleSyncplayState as error:
        raise HTTPException(
            409,
            detail={"message": "Playback state is out of date.", "group": error.state},
        )
    await hub.broadcast({"version": 1, "type": "group", "group": state})
    return state


async def _syncplay_socket_identity(websocket: WebSocket):
    participant = websocket.headers.get(
        "x-zenstream-participant"
    ) or websocket.query_params.get("participantId")
    try:
        account = await run_auth(websocket_account, websocket)
    except WorkerLaneOverloaded:
        await websocket.accept()
        await _close_syncplay_socket_busy(websocket)
        return None
    user_id = account["id"] if account else None
    if (
        not user_id
        or not participant
        or len(participant) > MAX_SYNCPLAY_PARTICIPANT_LENGTH
        or any(ord(character) < 32 for character in participant)
    ):
        await websocket.close(code=1008)
        return None
    return user_id, participant


async def _close_syncplay_socket_busy(websocket: WebSocket) -> None:
    await websocket.close(code=1013, reason="Orchestrator is busy. Retry shortly.")


async def _initialize_syncplay_socket(
    websocket: WebSocket, user_id: str, participant: str, epoch: int
) -> bool:
    initial = await hub.run_lifecycle(
        user_id, participant, epoch, _syncplay_socket_initial_sync, connected=True
    )
    if initial is None:
        return False
    changed, groups = initial
    for state in changed:
        await _broadcast_group(state, identity=(user_id, participant), epoch=epoch)
    return await hub.finish_initial(
        websocket,
        {"version": 1, "type": "groups", "groups": groups},
    )


async def _receive_syncplay_socket_messages(websocket: WebSocket) -> None:
    while True:
        message = await websocket.receive_json()
        if message.get("type") != "clock":
            continue
        received = time.time()
        await hub.send(
            websocket,
            {
                "version": 1,
                "type": "clock",
                "clientSentAt": message.get("clientSentAt"),
                "serverReceivedAt": received,
                "serverSentAt": time.time(),
            },
        )


async def _finish_syncplay_socket(websocket: WebSocket) -> None:
    identity, epoch = await hub.remove(websocket)
    if identity and not await hub.sockets_for(*identity):
        await hub.schedule_disconnect_cleanup(*identity, epoch)


@router.websocket("/api/ws/syncplay")
async def syncplay_socket(websocket: WebSocket):
    identity = await _syncplay_socket_identity(websocket)
    if identity is None:
        return
    user_id, participant = identity
    epoch = await hub.connect(websocket, user_id, participant, initialize=True)
    try:
        if await _initialize_syncplay_socket(websocket, user_id, participant, epoch):
            await _receive_syncplay_socket_messages(websocket)
    except WebSocketDisconnect:
        pass
    except WorkerLaneOverloaded:
        await _close_syncplay_socket_busy(websocket)
    finally:
        await _finish_syncplay_socket(websocket)


async def _server_settings(request, username, token, change=None, *, preview=False):
    actor, _ = await _root_admin_request_async(request, username, token)
    try:
        result = await run_control(
            lambda: server_settings.settings(
                Config().database, change, actor, preview=preview
            )
        )
    except server_settings.Conflict as error:
        raise HTTPException(409, str(error)) from None
    except ValueError:
        raise HTTPException(
            422, "Invalid or externally managed server setting."
        ) from None
    return result


@router.get("/api/admin/settings")
async def read_server_settings(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    return await _server_settings(request, Username, TOKEN)


@router.patch("/api/admin/settings")
async def change_server_settings(
    request: Request,
    change: server_settings.SettingsChange,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    return await _server_settings(request, Username, TOKEN, change)


@router.post("/api/admin/settings/validate")
async def validate_server_settings(
    request: Request,
    change: server_settings.SettingsChange,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    return await _server_settings(request, Username, TOKEN, change, preview=True)


@router.get("/api/admin/settings/restart-required")
async def settings_restart_required(
    request: Request,
    Username: str | None = Header(None),
    TOKEN: str | None = Header(None),
):
    result = await _server_settings(request, Username, TOKEN)
    return {
        "revision": result["revision"],
        "settings": [
            key for key, value in result["settings"].items() if value["restartRequired"]
        ],
    }
