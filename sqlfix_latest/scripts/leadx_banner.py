"""Prints the public link and the demo logins once everything is up, so they are not buried in startup logs.

The link comes from cloudflared's quick-tunnel metrics endpoint. If the tunnel is off or unreachable it says so and still prints the local address."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import httpx

TUNNEL = os.getenv("LEADX_TUNNEL_METRICS", "http://tunnel:2000/quicktunnel")
STATE = Path(os.getenv("LEADX_STATE_DIR", "/var/lib/leadx"))


def tunnel_hostname(deadline_s: float = 180.0, fetch=httpx.get, sleep=time.sleep) -> str | None:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            host = (fetch(TUNNEL, timeout=5).json() or {}).get("hostname") or ""
            if host:
                return host
        except Exception:
            pass
        sleep(3)
    return None


def render(host: str | None, demo: str) -> str:
    lines = ["Acelune is running", ""]
    lines += [f"Public link (share it):  https://{host}"] if host else ["Public link: not available (tunnel did not start). Use the local link below."]
    lines += ["Local link:              http://localhost:3000", "", *(demo.splitlines() or ["Demo logins: skipped (LEADX_SEED_DEMO=0). Sign up in the portal."])]
    width = max(len(x) for x in lines) + 4
    return "\n" + "#" * width + "\n" + "\n".join(f"  {x}" for x in lines) + "\n" + "#" * width + "\n"


def main() -> int:
    demo = (STATE / "demo_login.txt").read_text() if (STATE / "demo_login.txt").exists() else ""
    print(render(tunnel_hostname() if os.getenv("LEADX_TUNNEL", "1") != "0" else None, demo), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
