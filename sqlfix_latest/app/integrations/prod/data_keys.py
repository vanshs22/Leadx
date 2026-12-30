"""Paid data providers whose keys an admin adds on the Keys screen. No key, no call.

The callers read environment variables, so the active key of each provider is copied there. A key set on the server itself
always wins. shortcut: copied per process every minute; read the pool at call time if keys must switch faster.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

import httpx

logger = logging.getLogger("lead_engine.data_keys")

PROVIDERS = {"hunter": "HUNTER_API_KEY", "prospeo": "PROSPEO_API_KEY", "millionverifier": "MILLIONVERIFIER_API_KEY",
             "zerobounce": "ZEROBOUNCE_API_KEY", "neverbounce": "NEVERBOUNCE_API_KEY",
             "serper": "SERPER_API_KEY", "outscraper": "OUTSCRAPER_API_KEY", "dataforseo": "DATAFORSEO_AUTH",  # DataForSEO: "login:password"
             "apollo": "APOLLO_API_KEY", "lusha": "LUSHA_API_KEY", "coresignal": "CORESIGNAL_API_KEY", "crunchbase": "CRUNCHBASE_API_KEY",
             "peopledatalabs": "PDL_API_KEY", "fullenrich": "FULLENRICH_API_KEY", "google_places": "GOOGLE_PLACES_API_KEY"}
_from_pool: set[str] = set()
_theirs: ContextVar[dict] = ContextVar("customer_data_keys", default={})


def key(name: str) -> str:
    """The customer's own key while one of their lookups runs, else the server's."""
    return _theirs.get().get(name) or os.getenv(name, "")


def theirs(name: str) -> bool:
    return name in _theirs.get()


@contextmanager
def customer_keys(keys: dict):
    """Run lookups on a customer's keys. Their use is not counted against the server's limits."""
    token = _theirs.set(keys)
    try:
        yield
    finally:
        _theirs.reset(token)


def note_error(provider: str, error: str | None) -> None:
    """Blocking. Keep the last failure on the key, so the admin screen can show it. A success clears it."""
    name = PROVIDERS.get(provider)
    if not name or name in _theirs.get() or not os.getenv(name):
        return
    try:
        from app.memory.supabase_client import get_supabase
        get_supabase().table("api_key_pool").update({"last_error": (error or "")[:200] or None}).eq("provider", provider).eq("key_value", os.getenv(name)).execute()
    except Exception as exc:  # the column arrives with a migration
        logger.debug("last error not saved: %s", type(exc).__name__)


def sync_env() -> None:
    """Blocking. Set each provider's variable from its active pool key, and clear it once that key is off or used up."""
    try:
        from app.memory.supabase_client import get_supabase
        rows = get_supabase().table("api_key_pool").select("*").eq("status", "active").in_("provider", list(PROVIDERS)).execute().data or []
    except Exception as exc:
        logger.warning("data keys not read: %s", type(exc).__name__)
        return
    active = {r["provider"]: r["key_value"] for r in rows if not over_month(r)}
    for provider, name in PROVIDERS.items():
        if os.getenv(name) and name not in _from_pool:
            continue
        if active.get(provider):
            os.environ[name] = active[provider]
            _from_pool.add(name)
        elif name in _from_pool:
            os.environ.pop(name, None)
            _from_pool.discard(name)


def start() -> None:
    """Keep the variables in step with the pool for as long as the process lives."""
    def loop() -> None:
        while True:
            sync_env()
            time.sleep(60)
    threading.Thread(target=loop, name="data-keys", daemon=True).start()


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def over_month(row: dict) -> bool:
    return bool(row.get("monthly_limit")) and row.get("usage_month") == _month() and (row.get("month_used") or 0) >= row["monthly_limit"]


def used(provider: str) -> None:
    """Blocking. Count one paid call against the key's total and monthly limits."""
    from app.integrations.prod.key_pool import increment_usage
    if PROVIDERS[provider] in _theirs.get():
        return
    key = os.getenv(PROVIDERS[provider])
    if not key:
        return
    increment_usage.__sync__(provider, key)  # the plain call returns a coroutine that nothing would run
    try:
        from app.memory.supabase_client import get_supabase
        table = get_supabase().table
        rows = table("api_key_pool").select("*").eq("provider", provider).eq("key_value", key).limit(1).execute().data or []
        if not rows or "month_used" not in rows[0]:  # the key came from the server, or the database file is not applied yet
            return
        row = rows[0]
        # shortcut: two processes can read the same count and lose one; add it inside the database if caps must be exact.
        row["month_used"] = (row.get("month_used") or 0) + 1 if row.get("usage_month") == _month() else 1
        row["usage_month"] = _month()
        table("api_key_pool").update({"month_used": row["month_used"], "usage_month": row["usage_month"]}).eq("id", row["id"]).execute()
        if over_month(row):
            sync_env()
    except Exception as exc:
        logger.warning("monthly use not counted: %s", type(exc).__name__)


# provider -> (account address, where the key goes). None of these calls is billed.
_ACCOUNT = {"hunter": ("https://api.hunter.io/v2/account", "api_key"), "prospeo": ("https://api.prospeo.io/account-information", "header:X-KEY"),
            "millionverifier": ("https://api.millionverifier.com/api/v3/credits", "api"), "zerobounce": ("https://api.zerobounce.net/v2/getcredits", "api_key"),
            "neverbounce": ("https://api.neverbounce.com/v4/account/info", "key"), "serper": ("https://google.serper.dev/account", "header:X-API-KEY"),
            "outscraper": ("https://api.app.outscraper.com/profile/balance", "header:X-API-KEY"),
            "dataforseo": ("https://api.dataforseo.com/v3/appendix/user_data", "basic"),
            "apollo": ("https://api.apollo.io/api/v1/auth/health", "header:x-api-key"),
            "lusha": ("https://api.lusha.com/v3/account/usage", "header:api_key"),
            "fullenrich": ("https://app.fullenrich.com/api/v2/account/credits", "bearer")}


def check_key(provider: str, key: str) -> dict:
    """Blocking. Ask the provider whether it accepts this key. The key is never part of the answer."""
    if provider not in _ACCOUNT:
        return {"ok": False, "detail": "This provider has no free way to test a key."}
    url, how = _ACCOUNT[provider]
    params, headers, auth = {}, {}, None
    if how == "bearer":
        headers["Authorization"] = f"Bearer {key}"
    elif how.startswith("header:"):
        headers[how[7:]] = key
    elif how == "basic":
        auth = tuple(key.split(":", 1)) if ":" in key else (key, "")
    else:
        params[how] = key
    try:
        r = httpx.get(url, params=params, headers=headers, auth=auth, timeout=20)
        body = r.json()
    except (httpx.HTTPError, ValueError):
        return {"ok": False, "detail": "The provider could not be reached. Try again."}
    # NeverBounce and MillionVerifier answer a wrong key with status 200
    refused = r.status_code != 200 or (isinstance(body, dict) and (body.get("status") == "auth_failure" or body.get("result") == "error" or bool(body.get("error")) or body.get("is_logged_in") is False))
    return {"ok": not refused, "detail": "The provider accepted the key." if not refused else f"The provider refused the key (HTTP {r.status_code})."}
