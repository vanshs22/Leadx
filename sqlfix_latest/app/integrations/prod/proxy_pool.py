"""Optional rotating pool of clean proxies for outbound scrape and enrichment fetches.

The pool auto-starts via proxy_autostart (background refresh + local serve).
When neither ``PROXY_POOL_URL`` nor ``PROXY_POOL_FILE`` is set and autostart is
off, every helper returns immediately and callers keep the existing direct path.

A proxy that times out, errors, or answers 403/429 is cooled down and skipped.
An empty or unreachable pool falls back to a direct request.

Internal hosts, private addresses, and paid/API endpoints are never proxied.
Pytest and ``LOCAL_VALIDATION_MODE`` keep the direct path unless a test opts in
with ``LEADX_PROXY_ROTATION_IN_TESTS=1``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

logger = logging.getLogger("lead_engine.proxy_pool")

_BLOCK_STATUS = {401, 403, 429, 451}
_API_HOST_SUFFIXES = (
    "supabase.co", "supabase.in", "stripe.com", "razorpay.com", "nowpayments.io",
    "serper.dev", "googleapis.com", "openai.com", "anthropic.com", "groq.com",
    "openrouter.ai", "hunter.io", "apollo.io", "peopledatalabs.com",
    "abuseipdb.com", "ipqualityscore.com",
)
_pool: list[str] = []
_cooldown: dict[str, float] = {}
_index = 0
_loaded_at = 0.0
_refresh_task: Optional[asyncio.Task] = None


def reset_state() -> None:
    """Clear cache, rotation cursor, and cooldowns. Used by tests."""
    global _pool, _cooldown, _index, _loaded_at, _refresh_task
    _pool, _cooldown, _index, _loaded_at = [], {}, 0, 0.0
    _refresh_task = None


def _ttl() -> float:
    try:
        return max(5.0, float(os.getenv("PROXY_POOL_TTL", "300")))
    except ValueError:
        return 300.0


def _cooldown_s() -> float:
    try:
        return max(1.0, float(os.getenv("PROXY_POOL_COOLDOWN", "120")))
    except ValueError:
        return 120.0


def _min_score() -> int:
    try:
        return int(os.getenv("PROXY_POOL_MIN_SCORE", "60"))
    except ValueError:
        return 60


def pool_url() -> str:
    return (os.getenv("PROXY_POOL_URL") or "").strip()


def pool_file() -> str:
    return (os.getenv("PROXY_POOL_FILE") or "").strip()


def configured() -> bool:
    return bool(pool_url() or pool_file())


def _offline_run() -> bool:
    if os.getenv("LEADX_PROXY_ROTATION_IN_TESTS", "").lower() in ("1", "true", "yes"):
        return False
    if os.getenv("LOCAL_VALIDATION_MODE", "").lower() in ("1", "true", "yes"):
        return True
    return bool(os.getenv("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def active() -> bool:
    # Trigger autostart on first check so the pool is available without manual setup
    if not _offline_run() and os.getenv("LEADX_PROXY_AUTOSTART", "1") != "0":
        try:
            from app.integrations.prod.proxy_autostart import ensure_started
            ensure_started()
        except Exception:
            pass
    return configured() and not _offline_run() and os.getenv("LEADX_PROXY_ROTATION", "1") != "0"


def _host_is_internal(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    if not h or h == "localhost" or h.endswith((".local", ".internal", ".localhost", ".lan")):
        return True
    if "." not in h and ":" not in h:
        return True  # docker service names such as searxng, redis, api
    try:
        import ipaddress
        addr = ipaddress.ip_address(h.split("%", 1)[0])
        return not addr.is_global
    except ValueError:
        return False


def should_proxy_url(url: str) -> bool:
    """True when this URL is a public scrape/enrichment fetch that may use the pool."""
    if not active():
        return False
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if _host_is_internal(host):
        return False
    if any(host == s or host.endswith("." + s) for s in _API_HOST_SUFFIXES):
        return False
    pool_host = urlparse(pool_url()).hostname if pool_url() else None
    if pool_host and host == pool_host.lower():
        return False
    return True


def _socks_ok() -> bool:
    try:
        import socksio  # noqa: F401
        return True
    except ImportError:
        return False


def _accept(addr: str, score: Optional[int] = None) -> Optional[str]:
    raw = (addr or "").strip()
    if not raw or raw.startswith("#"):
        return None
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https", "socks4", "socks5") or not parsed.hostname or not parsed.port:
        return None
    if parsed.scheme.startswith("socks") and not _socks_ok():
        return None
    if score is not None and score < _min_score():
        return None
    return f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"


def _rows_from_payload(payload) -> list[str]:
    rows = payload.get("proxies") if isinstance(payload, dict) else payload
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(rows, list):
        return out
    for row in rows:
        if isinstance(row, str):
            addr, score, status = row, None, "clean"
        elif isinstance(row, dict):
            addr = str(row.get("addr") or "")
            score = row.get("score")
            status = str(row.get("status") or "clean")
            try:
                score = int(score) if score is not None else None
            except (TypeError, ValueError):
                score = None
        else:
            continue
        if status and status != "clean":
            continue
        accepted = _accept(addr, score)
        if accepted and accepted not in seen:
            seen.add(accepted)
            out.append(accepted)
    return out


def _load_file(path: str) -> list[str]:
    text = Path(path).read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []
    if path.endswith(".jsonl") or (stripped[0] == "{" and "\n" in stripped):
        rows = []
        for line in stripped.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append(line)
        return _rows_from_payload(rows)
    if stripped[0] in "[{":
        return _rows_from_payload(json.loads(stripped))
    return _rows_from_payload(stripped.splitlines())


def _fetch_url(url: str) -> list[str]:
    import httpx
    sep = "&" if "?" in url else "?"
    target = url if "min_score=" in url else f"{url}{sep}min_score={_min_score()}&limit=200"
    with httpx.Client(timeout=2.0, follow_redirects=False) as client:
        r = client.get(target)
        r.raise_for_status()
        return _rows_from_payload(r.json())


def load_now() -> list[str]:
    """Load the pool from the file or URL. Failures leave the previous cache in place."""
    global _pool, _loaded_at
    try:
        if pool_file():
            loaded = _load_file(pool_file())
        elif pool_url():
            loaded = _fetch_url(pool_url())
        else:
            loaded = []
        _pool = loaded
        _loaded_at = time.time()
        return list(_pool)
    except Exception as exc:
        logger.info("proxy pool refresh skipped: %s", type(exc).__name__)
        _loaded_at = time.time()
        return list(_pool)


async def refresh() -> list[str]:
    return await asyncio.to_thread(load_now)


def _schedule_refresh() -> None:
    global _refresh_task
    if time.time() - _loaded_at < _ttl() and (_pool or _loaded_at):
        return
    if pool_file():
        load_now()
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _refresh_task is not None and not _refresh_task.done():
        return
    _refresh_task = loop.create_task(refresh())


def _healthy() -> list[str]:
    now = time.time()
    return [p for p in _pool if _cooldown.get(p, 0) <= now]


def next_proxy(url: str = "") -> Optional[str]:
    """Next clean proxy for this URL, or None to keep the direct path."""
    global _index
    if url and not should_proxy_url(url):
        return None
    if not url and not active():
        return None
    _schedule_refresh()
    healthy = _healthy()
    if not healthy:
        return None
    proxy = healthy[_index % len(healthy)]
    _index += 1
    return proxy


def proxy_for_url(url: str) -> Optional[str]:
    return next_proxy(url)


def mark_unhealthy(proxy: Optional[str], reason: str = "") -> None:
    if not proxy:
        return
    _cooldown[proxy] = time.time() + _cooldown_s()
    if reason:
        logger.info("proxy cooled down (%s)", reason[:80])


def is_block_status(status: Optional[int]) -> bool:
    return isinstance(status, int) and status in _BLOCK_STATUS
