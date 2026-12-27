from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import time
from urllib.parse import urlsplit

from app.logging_config import get_logger
from app.models.account import Account
from app.models.playback_access_lease import (
    PLAYBACK_ACCESS_LEASE_PREFIX,
    PlaybackAccessLeaseStore,
)
from fastapi import HTTPException, Request, WebSocket

logger = get_logger("client_auth")

ARTWORK_TICKET_TTL_SECONDS = 7 * 24 * 60 * 60
_TICKET_TTL_LIMITS = {
    "resource": 15 * 60,
    "socket": 60,
    "artwork": ARTWORK_TICKET_TTL_SECONDS,
}
_RESERVED_TICKET_CLAIMS = {"uid", "kind", "iat", "exp"}
CLIENT_SESSION_COOKIE = "__Host-zenstream-session"
DEV_CLIENT_SESSION_COOKIE = "zenstream-session"
DEV_CLIENT_SESSION_COOKIE_PREFIX = f"{DEV_CLIENT_SESSION_COOKIE}-"
REFRESH_SESSION_COOKIE = "__Host-zenstream-refresh"
DEV_REFRESH_SESSION_COOKIE = "zenstream-refresh"
DEV_REFRESH_SESSION_COOKIE_PREFIX = f"{DEV_REFRESH_SESSION_COOKIE}-"
AUTH_FLOW_HEADER = "X-ZenStream-Auth-Flow"
AUTH_FLOW_VERSION = "refresh-v1"
_DEFAULT_BROWSER_ORIGINS = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3001",
)
_PRIVATE_LAN_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_DEV_LAN_ORIGIN_REGEX = (
    r"^http://(?:(?:10(?:\.\d{1,3}){3})|"
    r"(?:172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})|"
    r"(?:192\.168(?:\.\d{1,3}){2})):300[01]$"
)


def _normalized_origin(value: str | None) -> str | None:
    parsed = urlsplit(value or "")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def browser_origins() -> list[str]:
    from app.server_settings import current

    values = list(current("corsOrigins"))
    public_web_url = current("publicWebUrl")
    if public_web_url:
        values.append(public_web_url)
    values.extend(_DEFAULT_BROWSER_ORIGINS)
    return list(dict.fromkeys(filter(None, map(_normalized_origin, values))))


def browser_origin_regex() -> str | None:
    """Allow a private-IP Next.js dev origin only while the reloader is enabled."""
    return _DEV_LAN_ORIGIN_REGEX if _dev_reloader_enabled() else None


def administrator_origin_allowed(request: Request) -> bool:
    supplied = _normalized_origin(request.headers.get("origin"))
    if supplied is None:
        return False
    direct = _normalized_origin(
        f"{request.url.scheme}://{request.headers.get('host', request.url.netloc)}"
    )
    forwarded = _normalized_origin(
        f"{request.headers.get('x-forwarded-proto', request.url.scheme)}://"
        f"{request.headers.get('x-forwarded-host', '')}"
    )
    return supplied in {direct, forwarded, *browser_origins()}


def _request_hostname(request: Request) -> str:
    try:
        return (request.url.hostname or "").rstrip(".").lower()
    except (UnicodeError, ValueError):
        return ""


def _request_port(request: Request) -> int:
    try:
        port = request.url.port
    except ValueError:
        port = None
    if port is not None:
        return port
    return 443 if request.url.scheme == "https" else 80


def _is_loopback_host(hostname: str) -> bool:
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _dev_reloader_enabled() -> bool:
    return os.getenv("USE_RELOADER", "").strip().lower() in {"1", "true", "yes"}


def _is_private_lan_host(hostname: str) -> bool:
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return any(
        address.version == network.version and address in network
        for network in _PRIVATE_LAN_NETWORKS
    )


def cookie_secure(request: Request) -> bool:
    """Require HTTPS outside loopback, except private LAN hosts in dev reload mode."""
    if request.url.scheme == "https":
        return True
    hostname = _request_hostname(request)
    if _is_loopback_host(hostname):
        return False
    return not (_dev_reloader_enabled() and _is_private_lan_host(hostname))


def session_cookie_name(request: Request) -> str:
    if cookie_secure(request):
        return CLIENT_SESSION_COOKIE
    return f"{DEV_CLIENT_SESSION_COOKIE_PREFIX}{_request_port(request)}"


def refresh_cookie_name(request: Request) -> str:
    if cookie_secure(request):
        return REFRESH_SESSION_COOKIE
    return f"{DEV_REFRESH_SESSION_COOKIE_PREFIX}{_request_port(request)}"


def _session_cookie_token(request: Request) -> str | None:
    primary = request.cookies.get(session_cookie_name(request))
    if primary:
        return primary
    # Accept the unscoped loopback cookie during the migration window. Login and
    # logout expire it so separate local Orchestrator ports stop overwriting one
    # another as soon as the client next authenticates.
    if not cookie_secure(request):
        return request.cookies.get(DEV_CLIENT_SESSION_COOKIE)
    return None


def refresh_cookie_token(request: Request) -> str | None:
    primary = request.cookies.get(refresh_cookie_name(request))
    if primary:
        return primary
    if not cookie_secure(request):
        return request.cookies.get(DEV_REFRESH_SESSION_COOKIE)
    return None


def bearer_token(value: str | None) -> str | None:
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def _account_session_token(request: Request) -> str | None:
    return bearer_token(request.headers.get("authorization")) or _session_cookie_token(
        request
    )


def confirmed_session_revocation(request: Request) -> dict[str, str] | None:
    return Account().confirmed_session_revocation(
        _account_session_token(request), refresh_cookie_token(request)
    )


def require_account(request: Request) -> tuple[dict, str]:
    token = _account_session_token(request)
    account = getattr(request.state, "authenticated", None)
    if account is None:
        account = Account().authenticate_token(token)
    if not account or not token:
        raise HTTPException(401, "Authentication required.")
    return account, token


def require_browser_account(request: Request) -> tuple[dict, str]:
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not (
        administrator_origin_allowed(request)
    ):
        raise HTTPException(403, "Cross-site administrator request rejected.")
    token = _session_cookie_token(request)
    account = Account().authenticate_token(token)
    if not account or not token:
        raise HTTPException(401, "Authentication required.")
    return account, token


def require_browser_administrator(
    request: Request, *, root: bool = False
) -> tuple[dict, str]:
    """Use the browser cookie and the database's current role for administration."""
    account, token = require_browser_account(request)
    role = Account().role_for_user(account["id"])
    if role not in {"admin", "root"} or (root and role != "root"):
        detail = (
            "Root administrator access is required."
            if root
            else "Administrator access is required."
        )
        raise HTTPException(403, detail)
    return {**account, "role": role}, token


def session_id_for_token(token: str | None) -> str | None:
    """Resolve the server-owned session id without exposing it as identity."""
    return Account().session_id_for_token(token)


def optional_account(request: Request) -> tuple[dict, str] | None:
    token = bearer_token(request.headers.get("authorization")) or _session_cookie_token(
        request
    )
    account = getattr(request.state, "authenticated", None)
    if account is None:
        account = Account().authenticate_token(token)
    return (account, token) if account and token else None


def _secret() -> bytes:
    value = os.getenv("SECRET_KEY", "")
    if not value:
        raise HTTPException(503, "Orchestrator secret is not configured.")
    return value.encode("utf-8")


def issue_ticket(user_id: str, kind: str, ttl: int, **claims) -> str:
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("A ticket user is required.")
    maximum_ttl = _TICKET_TTL_LIMITS.get(kind)
    if maximum_ttl is None or not isinstance(ttl, int) or ttl < 1 or ttl > maximum_ttl:
        raise ValueError("Invalid ticket kind or lifetime.")
    if _RESERVED_TICKET_CLAIMS.intersection(claims):
        raise ValueError("Ticket claims may not replace reserved claims.")
    issued_at = int(time.time())
    payload = {
        "uid": user_id,
        "kind": kind,
        "iat": issued_at,
        "exp": issued_at + ttl,
        **claims,
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).rstrip(b"=")
    signature = hmac.new(_secret(), encoded, hashlib.sha256).digest()
    return f"{encoded.decode()}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"


def read_ticket(
    value: str | None,
    kind: str | None = None,
    expected_claims: dict | None = None,
) -> dict:
    try:
        raw = str(value or "")
        if len(raw) > 4096 or raw.count(".") != 1:
            raise ValueError
        encoded, supplied = raw.split(".", 1)
        actual = base64.urlsafe_b64decode(supplied + "=" * (-len(supplied) % 4))
        if len(actual) != hashlib.sha256().digest_size:
            raise ValueError
        expected = hmac.new(_secret(), encoded.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(actual, expected):
            raise ValueError
        payload = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        )
        now = int(time.time())
        if not isinstance(payload, dict):
            raise ValueError
        ticket_kind = payload.get("kind")
        user_id = payload.get("uid")
        issued_at = payload.get("iat")
        expires_at = payload.get("exp")
        maximum_ttl = _TICKET_TTL_LIMITS.get(ticket_kind)
        if (
            not isinstance(user_id, str)
            or not user_id
            or not isinstance(issued_at, int)
            or not isinstance(expires_at, int)
            or maximum_ttl is None
            or issued_at > now + 30
            or expires_at <= now
            or expires_at - issued_at < 1
            or expires_at - issued_at > maximum_ttl
        ):
            raise ValueError
        if kind and ticket_kind != kind:
            raise ValueError
        for claim, expected_value in (expected_claims or {}).items():
            if payload.get(claim) != expected_value:
                raise ValueError
        return payload
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeError, binascii.Error):
        raise HTTPException(401, "Invalid or expired access ticket.")


def account_from_access(
    request: Request, kind: str = "resource", **expected_claims
) -> dict:
    authenticated = optional_account(request)
    access_token = request.query_params.get("access")
    if (
        kind == "resource"
        and access_token
        and access_token.startswith(PLAYBACK_ACCESS_LEASE_PREFIX)
    ):
        authenticated_user_id = authenticated[0]["id"] if authenticated else None
        authenticated_session_id = (
            Account().session_id_for_token(authenticated[1]) if authenticated else None
        )
        entity_id = request.path_params.get("entity_id")
        source_id = request.query_params.get("sourceId")
        playback_session_id = request.path_params.get("session_id")
        try:
            account = PlaybackAccessLeaseStore(Account().db).validate(
                access_token,
                user_id=authenticated_user_id,
                auth_session_id=authenticated_session_id,
                entity_id=entity_id,
                source_id=source_id,
                playback_session_id=playback_session_id,
                include_viewer=playback_session_id is not None,
            )
            request.state.playback_viewer_id = account.pop("playbackViewerId", None)
        except HTTPException as error:
            logger.warning(
                "playback lease authorization failed status=%s entity_id=%s source_id=%s session_id=%s",
                error.status_code,
                entity_id,
                source_id,
                playback_session_id,
            )
            raise
        logger.debug(
            "playback lease authorization succeeded entity_id=%s source_id=%s session_id=%s",
            entity_id,
            source_id,
            playback_session_id,
        )
        return account
    if authenticated:
        return authenticated[0]
    payload = read_ticket(access_token, kind, expected_claims or None)
    route_entity = request.path_params.get("entity_id")
    claimed_entity = payload.get("entity")
    if (
        claimed_entity is not None
        and route_entity is not None
        and claimed_entity != route_entity
    ):
        raise HTTPException(401, "Invalid or expired access ticket.")
    account_model = Account()
    rows = account_model.db.read_execute(
        "SELECT id,username,password,password_scheme,COALESCE(disabled,0) FROM users WHERE id=?",
        (payload.get("uid"),),
    )
    if not rows or rows[0][4]:
        raise HTTPException(401, "Account is unavailable.")
    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise HTTPException(401, "Invalid or expired access ticket.")
    if not account_model.session_is_valid(session_id, payload["uid"]):
        raise HTTPException(401, "Invalid or expired access ticket.")
    route_session_id = request.path_params.get("session_id")
    if claimed_entity is not None and route_session_id is not None:
        sessions = Account().db.read_execute(
            "SELECT 1 FROM playback_sessions WHERE id=? AND user_id=? AND entity_id=?",
            (route_session_id, payload["uid"], claimed_entity),
        )
        if not sessions:
            raise HTTPException(401, "Invalid or expired access ticket.")
    return account_model.public(rows[0])


def websocket_identity(websocket: WebSocket) -> tuple[dict, str] | None:
    ticket = websocket.query_params.get("ticket")
    if not ticket:
        return None
    try:
        payload = read_ticket(ticket, "socket")
    except HTTPException:
        return None
    account_model = Account()
    rows = account_model.db.read_execute(
        "SELECT id,username,password,password_scheme,COALESCE(disabled,0) FROM users WHERE id=?",
        (payload.get("uid"),),
    )
    if not rows or rows[0][4]:
        return None
    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not account_model.session_is_valid(
        session_id, payload["uid"]
    ):
        return None
    return account_model.public(rows[0]), session_id


def websocket_account(websocket: WebSocket) -> dict | None:
    identity = websocket_identity(websocket)
    return identity[0] if identity else None
