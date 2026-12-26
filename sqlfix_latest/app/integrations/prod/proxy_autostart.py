"""Auto-start the proxy finder so the pool is always available when needed.

No manual `proxyfinder.py update` or `serve` required. The system starts a
background refresh and an in-process HTTP server on first import (or on first
proxy request). Direct requests remain the fallback if the pool is empty.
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
_INTERVAL = int(os.getenv("PROXY_REFRESH_SECONDS", "3600"))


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


def _refresh_loop(tool: Path) -> None:
    while True:
        try:
            subprocess.run(
                [sys.executable, str(tool), "update"],
                timeout=600,
                capture_output=True,
                check=False,
            )
            logger.info("proxy pool refreshed")
        except Exception as exc:
            logger.debug("proxy refresh failed: %s", exc)
        time.sleep(max(300, _INTERVAL))


def _serve_loop(tool: Path) -> None:
    try:
        subprocess.run(
            [sys.executable, str(tool), "serve", "--port", str(_PORT)],
            check=False,
        )
    except Exception as exc:
        logger.debug("proxy serve exited: %s", exc)


def ensure_started() -> None:
    """Idempotent. Starts background refresh + local serve if not already running."""
    global _started
    if os.getenv("LEADX_PROXY_AUTOSTART", "1") == "0":
        return
    with _lock:
        if _started:
            return
        tool = _tool_path()
        if not tool.exists():
            logger.info("proxyfinder.py not found; auto-start skipped")
            return
        # Set the pool URL so proxy_pool picks it up automatically
        if not os.getenv("PROXY_POOL_URL"):
            os.environ["PROXY_POOL_URL"] = f"http://127.0.0.1:{_PORT}/proxies"
        threading.Thread(target=_serve_loop, args=(tool,), daemon=True, name="proxy-serve").start()
        threading.Thread(target=_refresh_loop, args=(tool,), daemon=True, name="proxy-refresh").start()
        _started = True
        logger.info("proxy autostart launched (port %s)", _PORT)


# Auto-start on import unless disabled
try:
    ensure_started()
except Exception:
    pass
