"""Always-on proxy pool for discovery and enrichment.

On deploy / process start the system:
  1. Starts proxyfinder serve on localhost.
  2. Runs an immediate update so only scored, clean proxies are available.
  3. Refreshes in the background.

Only proxies with score >= PROXY_POOL_MIN_SCORE (default 70) are served.
If the pool is empty or unreachable, callers fall back to direct (no breakage).
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger("lead_engine.proxy_autostart")

_started = False
_lock = threading.Lock()
_PORT = int(os.getenv("PROXY_POOL_PORT", "8099"))
_INTERVAL = int(os.getenv("PROXY_REFRESH_SECONDS", "1800"))
_MIN_SCORE = int(os.getenv("PROXY_POOL_MIN_SCORE", "70"))


def _tool_path() -> Path:
    here = Path(__file__).resolve()
    for candidate in (
        here.parents[3] / "tools" / "proxyfinder.py",
        here.parents[2] / "tools" / "proxyfinder.py",
        Path.cwd() / "tools" / "proxyfinder.py",
        Path.cwd() / "sqlfix_latest" / "tools" / "proxyfinder.py",
    ):
        if candidate.exists():
            return candidate
    return Path("tools/proxyfinder.py")


def _run_update(tool: Path) -> None:
    try:
        subprocess.run(
            [sys.executable, str(tool), "update"],
            timeout=900,
            capture_output=True,
            check=False,
        )
        logger.info("proxy update finished (min_score=%s)", _MIN_SCORE)
    except Exception as exc:
        logger.warning("proxy update failed: %s", exc)


def _refresh_loop(tool: Path) -> None:
    # First update immediately so the pool has good proxies before discovery runs
    _run_update(tool)
    while True:
        time.sleep(max(300, _INTERVAL))
        _run_update(tool)


def _serve_loop(tool: Path) -> None:
    try:
        subprocess.run(
            [sys.executable, str(tool), "serve", "--port", str(_PORT)],
            check=False,
        )
    except Exception as exc:
        logger.warning("proxy serve exited: %s", exc)


def _autostart_disabled() -> bool:
    if os.getenv("LEADX_PROXY_AUTOSTART", "1") == "0":
        return True
    if os.getenv("LOCAL_VALIDATION_MODE", "").lower() in ("1", "true", "yes"):
        return True
    if os.getenv("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    # GitHub Actions sets CI=true. Keep pytest/CI on the direct path unless a pool is configured.
    if os.getenv("CI", "").lower() in ("1", "true", "yes"):
        return not (os.getenv("PROXY_POOL_URL") or os.getenv("PROXY_POOL_FILE"))
    return False


def ensure_started() -> None:
    """Start serve + background refresh. Idempotent. Called on import and before discovery/enrichment."""
    global _started
    if _autostart_disabled():
        return
    with _lock:
        if _started:
            return
        tool = _tool_path()
        if not tool.exists():
            logger.warning("proxyfinder.py not found; proxy autostart skipped")
            return
        if not os.getenv("PROXY_POOL_URL"):
            os.environ["PROXY_POOL_URL"] = f"http://127.0.0.1:{_PORT}/proxies"
        if not os.getenv("PROXY_POOL_MIN_SCORE"):
            os.environ["PROXY_POOL_MIN_SCORE"] = str(_MIN_SCORE)
        threading.Thread(target=_serve_loop, args=(tool,), daemon=True, name="proxy-serve").start()
        threading.Thread(target=_refresh_loop, args=(tool,), daemon=True, name="proxy-refresh").start()
        _started = True
        logger.info("proxy always-on started (port %s, min_score %s)", _PORT, _MIN_SCORE)


def ensure_ready(timeout: float = 30.0) -> bool:
    """Block briefly so discovery/enrichment has good proxies before the first fetch.

    Returns True if at least one clean proxy is available, else False (caller falls back to direct).
    """
    ensure_started()
    url = os.getenv("PROXY_POOL_URL") or f"http://127.0.0.1:{_PORT}/proxies"
    deadline = time.time() + max(1.0, timeout)
    while time.time() < deadline:
        try:
            import httpx
            r = httpx.get(f"{url}?min_score={_MIN_SCORE}&limit=1", timeout=3.0)
            if r.status_code == 200:
                data = r.json()
                if data.get("count", 0) > 0 or data.get("proxies"):
                    return True
        except Exception as exc:
            logger.debug("proxy pool probe failed: %s", type(exc).__name__)
        time.sleep(2)
    logger.info("proxy pool not ready yet; discovery/enrichment will fall back to direct")
    return False


# Start as soon as the module is imported (deploy / worker boot)
try:
    ensure_started()
except Exception as exc:
    logger.info("proxy autostart on import skipped: %s", type(exc).__name__)
