"""Lightweight proxy pool client for discovery scrapers.

Reads ``PROXY_POOL_URL`` when it is set. An empty value keeps direct requests.
The URL may be the proxyfinder base (``http://127.0.0.1:8099``) or the
``/proxies`` endpoint itself.
"""
from __future__ import annotations

import logging
import os
import random
from typing import Any

import requests

logger = logging.getLogger("lead_engine.proxy_client")


def pool_url() -> str:
    return (os.getenv("PROXY_POOL_URL") or "").strip().rstrip("/")


def _proxies_endpoint() -> str:
    base = pool_url()
    if not base:
        return ""
    return base if base.endswith("/proxies") else f"{base}/proxies"


def get_proxies(limit: int = 20, min_score: int = 60, country: str | None = None) -> list[dict[str, Any]]:
    """Fetch clean proxies from the local proxyfinder server."""
    endpoint = _proxies_endpoint()
    if not endpoint:
        return []
    try:
        params = {"limit": limit, "min_score": min_score}
        if country:
            params["country"] = country
        r = requests.get(endpoint, params=params, timeout=5)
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
    """requests.get that prefers a proxy from the pool when one is configured."""
    proxies = get_random_proxy()
    if proxies and "proxies" not in kwargs:
        kwargs["proxies"] = proxies
    return requests.get(url, **kwargs)
