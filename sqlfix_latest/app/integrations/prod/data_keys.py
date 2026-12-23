"""Paid data providers whose keys an admin adds on the Keys screen. No key, no call.

The callers read environment variables, so the active key of each provider is copied there. A key set on the server itself
always wins. shortcut: copied per process every minute; read the pool at call time if keys must switch faster.
"""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger("lead_engine.data_keys")

PROVIDERS = {"hunter": "HUNTER_API_KEY", "prospeo": "PROSPEO_API_KEY", "millionverifier": "MILLIONVERIFIER_API_KEY",
             "zerobounce": "ZEROBOUNCE_API_KEY", "neverbounce": "NEVERBOUNCE_API_KEY"}
_from_pool: set[str] = set()


def sync_env() -> None:
    """Blocking. Set each provider's variable from its active pool key, and clear it once that key is off or used up."""
    try:
        from app.memory.supabase_client import get_supabase
        rows = get_supabase().table("api_key_pool").select("provider,key_value").eq("status", "active").in_("provider", list(PROVIDERS)).execute().data or []
    except Exception as exc:
        logger.warning("data keys not read: %s", type(exc).__name__)
        return
    active = {r["provider"]: r["key_value"] for r in rows}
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


def used(provider: str) -> None:
    """Blocking. Count one paid call against the key's limit."""
    from app.integrations.prod.key_pool import increment_usage
    key = os.getenv(PROVIDERS[provider])
    if key:
        increment_usage(provider, key)
