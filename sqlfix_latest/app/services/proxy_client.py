"""Lightweight proxy pool client for discovery scrapers.

Uses the local proxyfinder serve endpoint (default http://127.0.0.1:8099)
or falls back to direct requests when the pool is unavailable.
"""
from __future__ import annotations

import logging
import os
import random
from typing import Any

import requests

logger = logging.getLogger("lead_engine.proxy_client")

PROXY_POOL_URL = os.getenv("PROXY_POOL_URL", "http://127.0.0.1:8099")


def get_proxies(limit: int = 20, min_score: int = 60, country: str | None = None) -> list[dict[str, Any]]:
    """Fetch clean proxies from the local proxyfinder server."""
    try:
        params = {"limit": limit, "min_score": min_score}
        if country:
            params["country"] = country
        r = requests.get(f"{PROXY_POOL_URL}/proxies", params=params, timeout=5)
        if r.status_code == 200:
            return r.json().get("proxies", [])
    except Exception as exc:
        logger.debug("proxy pool unavailable: %s", exc)
    return []


def get_random_proxy(min_score: int = 70) -> dict[str, str] | None:
    """Return a requests-compatible proxies dict, or None."""
    proxies = get_proxies(limit=30, min_score=min_score)
    if not proxies:
        return None
    chosen = random.choice(proxies)
    addr = chosen.get("addr")
    if not addr:
        return None
    return {"http": addr, "https": addr}


def requests_get(url: str, **kwargs) -> requests.Response:
    """requests.get that prefers a proxy from the pool."""
    proxies = get_random_proxy()
    if proxies and "proxies" not in kwargs:
        kwargs["proxies"] = proxies
    return requests.get(url, **kwargs)
