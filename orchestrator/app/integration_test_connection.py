"""Read-only connection checks for the dashboard's media integrations."""

import httpx
from app.bazarr import (
    BazarrConnectionStore,
    _normalize_address,
    _normalize_base_url,
    _parse_port,
)
from app.calendar import CalendarConnectionStore


def test_integration_connection(provider: str, values: dict) -> dict:
    """Test the proposed endpoint without saving settings or changing remote data."""
    if provider not in {"bazarr", "sonarr", "radarr"}:
        raise ValueError("Unsupported integration.")
    if not isinstance(values, dict):
        raise ValueError("Connection settings must be an object.")
    address = _normalize_address(values.get("address"))
    port = _parse_port(values.get("port"))
    base = _normalize_base_url(values.get("baseUrl"))
    ssl = values.get("useSsl")
    if type(ssl) is not bool:
        raise ValueError("useSsl must be a boolean.")
    version = values.get("apiVersion") or "v3"
    if version not in {"v3", "v5"} or (provider != "sonarr" and version != "v3"):
        raise ValueError("Unsupported API version.")
    key = str(values.get("apiKey") or "").strip()
    if not key:
        if provider == "bazarr":
            saved = BazarrConnectionStore().internal()
        else:
            saved = next(
                (
                    item
                    for item in CalendarConnectionStore().internal()
                    if item["provider"] == provider
                ),
                None,
            )
        if not saved:
            raise ValueError("Enter an API key to test this connection.")
        if (address, port, base, ssl) != (
            saved["address"],
            saved["port"],
            saved["baseUrl"],
            saved["useSsl"],
        ):
            raise ValueError("Enter the API key when changing the connection address.")
        key = saved["apiKey"]
    endpoint = (
        "/api/system/status"
        if provider == "bazarr"
        else f"/api/{version}/system/status"
    )
    url = f"{'https' if ssl else 'http'}://{address}:{port}{base}{endpoint}"
    try:
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            response = client.get(
                url, headers={"X-Api-Key": key, "Accept": "application/json"}
            )
        if response.status_code in {401, 403}:
            return {
                "ok": False,
                "code": "authentication",
                "message": "The service rejected the API key.",
            }
        if response.status_code == 404:
            return {
                "ok": False,
                "code": "endpoint",
                "message": "Status endpoint not found. Check the address, base URL and API version.",
            }
        if not response.is_success:
            return {
                "ok": False,
                "code": "http",
                "message": f"The service returned HTTP {response.status_code}.",
            }
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if provider == "bazarr":
            valid = (
                isinstance(payload, dict)
                and isinstance(payload.get("data"), dict)
                and bool(payload["data"].get("bazarr_version"))
            )
        else:
            valid = (
                isinstance(payload, dict)
                and bool(payload.get("version"))
                and str(payload.get("appName") or "").casefold() == provider
            )
        if not valid:
            return {
                "ok": False,
                "code": "response",
                "message": "The address returned an unexpected service response.",
            }
    except httpx.TimeoutException:
        return {
            "ok": False,
            "code": "timeout",
            "message": "The connection timed out. Check the address and network.",
        }
    except httpx.HTTPError:
        return {
            "ok": False,
            "code": "connection",
            "message": "Could not connect. Check the address, port and HTTPS setting.",
        }
    return {
        "ok": True,
        "code": "connected",
        "message": "Connection and API key verified.",
    }
