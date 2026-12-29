"""Read-only Geonix residential API helper.

When ``GEONIX_API_KEY`` is set and ``RESIDENTIAL_PROXY_URL`` is empty, LeadX
loads the account's residential lists and builds a rotating gateway URL.
Automatic calls are limited to list, download, and package-info endpoints.
Order and renewal endpoints are never called. The API key lives in the URL
path, so every log and error string is redacted before it leaves this module.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from typing import Any, Optional
from urllib.parse import quote, urlencode

logger = logging.getLogger("lead_engine.geonix")

_BASE = "https://geonix.com/personal/api/v1"
_ALLOWED_PATHS = (
    "resident/lists",
    "resident/package",
    "proxy/download/resident",
)
_KEY_IN_PATH = re.compile(r"(/personal/api/v1/)([^/\s?#]+)", re.I)
_LOGIN_LINE = re.compile(
    r"(?:LOGIN|USER)\s*[:=]\s*([^\s|;]+).*?(?:PASSWORD|PASS)\s*[:=]\s*([^\s|;]+)",
    re.I,
)
_AT_LINE = re.compile(r"^(?:https?://)?([^:@\s]+):([^@\s]+)@([^:/\s]+):(\d+)\s*$")
_cache_lock = threading.Lock()
_gateway_cache = ""
_gateway_loaded_at = 0.0
_package_cache: dict[str, Any] = {}
_package_loaded_at = 0.0
_CACHE_TTL = 300.0
_LOW_BYTES = 300 * 1024 * 1024  # warn under ~0.3 GB remaining


class GeonixError(RuntimeError):
    """Geonix request failed. Message text is already redacted."""


def api_key() -> str:
    return (os.getenv("GEONIX_API_KEY") or "").strip()


def configured() -> bool:
    return bool(api_key())


def reset_state() -> None:
    global _gateway_cache, _gateway_loaded_at, _package_cache, _package_loaded_at
    _gateway_cache = ""
    _gateway_loaded_at = 0.0
    _package_cache = {}
    _package_loaded_at = 0.0


def live_calls_allowed() -> bool:
    if os.getenv("GEONIX_API_IN_TESTS", "").lower() in ("1", "true", "yes"):
        return True
    if os.getenv("LOCAL_VALIDATION_MODE", "").lower() in ("1", "true", "yes"):
        return False
    if os.getenv("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return False
    if os.getenv("CI", "").lower() in ("1", "true", "yes"):
        return False
    return True


def redact_text(text: str) -> str:
    """Mask the Geonix API key in URLs, logs, and exception text."""
    raw = text or ""
    if not raw:
        return ""
    key = api_key()
    if key:
        raw = raw.replace(key, "***")
        raw = raw.replace(quote(key, safe=""), "***")
    return _KEY_IN_PATH.sub(r"\1***", raw)


def _country() -> str:
    return (os.getenv("GEONIX_COUNTRY", "US") or "").strip()


def _gateway_host() -> str:
    override = (os.getenv("GEONIX_GATEWAY_HOST") or "").strip()
    if override:
        return override
    country = _country().lower()
    if country in ("", "global", "any", "*"):
        return "res.geonix.com"
    if country == "us":
        return "us.res.geonix.com"
    return "res.geonix.com"


def _gateway_port() -> str:
    return (os.getenv("GEONIX_GATEWAY_PORT") or "10000").strip() or "10000"


def build_gateway_url(login: str, password: str) -> str:
    """Return a ``{session}`` rotating Geonix gateway URL. Credentials stay in the URL."""
    user = (login or "").strip()
    secret = password or ""
    country = _country()
    if country and country.lower() not in ("global", "any", "*"):
        user = f"{user}_c_{country}_s_{{session}}"
    else:
        user = f"{user}_s_{{session}}"
    host = _gateway_host()
    port = _gateway_port()
    return f"http://{quote(user, safe='_{}')}:{quote(secret, safe='')}@{host}:{port}"


def _path_ok(path: str) -> bool:
    clean = (path or "").strip().lstrip("/")
    return clean in _ALLOWED_PATHS


def _request_url(path: str, params: Optional[dict] = None) -> str:
    key = api_key()
    url = f"{_BASE}/{key}/{path.lstrip('/')}"
    if params:
        url = f"{url}?{urlencode(params)}"
    return url


def _http_get(path: str, params: Optional[dict] = None, accept: str = "application/json") -> Any:
    if not configured():
        raise GeonixError("GEONIX_API_KEY is not set")
    if not _path_ok(path):
        raise GeonixError("geonix path is not allowed")
    if not live_calls_allowed():
        raise GeonixError("geonix live calls disabled")
    import httpx
    url = _request_url(path, params)
    try:
        with httpx.Client(timeout=8.0, follow_redirects=False) as client:
            response = client.get(url, headers={"Accept": accept})
            response.raise_for_status()
            ctype = (response.headers.get("content-type") or "").lower()
            if "json" in ctype or (response.text or "").lstrip()[:1] in "{[":
                try:
                    return response.json()
                except Exception:
                    return response.text
            return response.text
    except GeonixError:
        raise
    except Exception as exc:
        raise GeonixError(redact_text(f"{type(exc).__name__}: {exc}")) from None


def _items_from_lists(payload: Any) -> list[dict]:
    if isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        items = data.get("items") if isinstance(data, dict) else None
        if isinstance(items, list):
            return [row for row in items if isinstance(row, dict)]
        if isinstance(payload.get("items"), list):
            return [row for row in payload["items"] if isinstance(row, dict)]
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    return []


def _creds_from_item(item: dict) -> tuple[str, str]:
    login = str(item.get("login") or item.get("user") or item.get("username") or "").strip()
    password = str(item.get("password") or item.get("pass") or "")
    return login, password


def parse_download_credentials(payload: Any) -> tuple[str, str]:
    """Extract login/password from a Geonix residential download body."""
    text = payload if isinstance(payload, str) else ""
    if isinstance(payload, dict):
        login, password = _creds_from_item(payload)
        if login and password:
            return login, password
        text = str(payload.get("data") or payload.get("text") or "")
    for line in (text or "").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        matched = _LOGIN_LINE.search(raw)
        if matched:
            return matched.group(1), matched.group(2)
        matched = _AT_LINE.match(raw)
        if matched:
            return matched.group(1), matched.group(2)
        parts = raw.split(":")
        if len(parts) >= 4 and parts[1].isdigit():
            return parts[2], ":".join(parts[3:])
    return "", ""


def _pick_list(items: list[dict]) -> Optional[dict]:
    wanted = (os.getenv("GEONIX_LIST_ID") or "").strip()
    if wanted:
        for item in items:
            if str(item.get("id") or "") == wanted:
                return item
        return None
    return items[0] if items else None


def fetch_lists() -> list[dict]:
    return _items_from_lists(_http_get("resident/lists"))


def download_list(list_id: Optional[str] = None) -> Any:
    params = {}
    if list_id:
        params["listId"] = list_id
    return _http_get("proxy/download/resident", params=params or None, accept="*/*")


def package_info() -> dict:
    """Read-only package traffic and expiry. Never places an order."""
    global _package_cache, _package_loaded_at
    payload = _http_get("resident/package")
    data = payload.get("data") if isinstance(payload, dict) else {}
    if not isinstance(data, dict):
        data = {}
    try:
        limit = int(data.get("traffic_limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    try:
        used = int(data.get("traffic_usage") or 0)
    except (TypeError, ValueError):
        used = 0
    remaining = max(0, limit - used) if limit else 0
    info = {
        "ok": bool(isinstance(payload, dict) and payload.get("status") == "success"),
        "is_active": bool(data.get("is_active")),
        "traffic_limit": limit,
        "traffic_usage": used,
        "traffic_remaining": remaining,
        "expired_at": data.get("expired_at"),
        "auto_renew": bool(data.get("auto_renew")),
        "low_bandwidth": bool(limit and remaining < max(_LOW_BYTES, int(limit * 0.1))),
    }
    _package_cache = info
    _package_loaded_at = time.time()
    if info["low_bandwidth"]:
        logger.warning("geonix residential traffic is low (%s bytes remaining)", remaining)
    return dict(info)


def gateway_template(force: bool = False) -> str:
    """Cached rotating gateway URL built from the Geonix API. Empty on failure."""
    global _gateway_cache, _gateway_loaded_at
    if not configured():
        return ""
    now = time.time()
    with _cache_lock:
        if not force and _gateway_cache and now - _gateway_loaded_at < _CACHE_TTL:
            return _gateway_cache
        try:
            items = fetch_lists()
            chosen = _pick_list(items)
            login, password = _creds_from_item(chosen or {})
            list_id = str((chosen or {}).get("id") or os.getenv("GEONIX_LIST_ID") or "")
            if not login or not password:
                downloaded = download_list(list_id or None)
                login, password = parse_download_credentials(downloaded)
            if not login or not password:
                raise GeonixError("geonix list has no login/password")
            _gateway_cache = build_gateway_url(login, password)
            _gateway_loaded_at = now
            logger.info("geonix residential gateway ready (%s)", redact_text(_gateway_host()))
            return _gateway_cache
        except Exception as exc:
            logger.info("geonix gateway skipped: %s", redact_text(str(exc))[:120])
            _gateway_loaded_at = now
            return _gateway_cache
