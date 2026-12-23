"""The customer's own sending mailboxes (SMTP, optionally IMAP for replies), saved as encrypted "smtp" connections.

Cold email goes out from these when a customer has any. Each starts slowly (10 a day, 5 more each day) up to its own
limit, and the one with the most room sends next.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

DEFAULT_LIMIT, START, STEP = 30, 10, 5


def check(config: dict) -> Optional[str]:
    """Why a mailbox cannot be used, or None. Hosts come from the customer, so private addresses are refused."""
    from app.integrations.prod.net_safety import is_public_url
    if not all(str(config.get(k) or "").strip() for k in ("host", "user", "password", "from_email")):
        return "A mailbox needs host, user, password and from_email."
    for key in ("host", "imap_host"):
        if config.get(key):
            ok, why = is_public_url(f"https://{str(config[key]).strip()}")
            if not ok:
                return f"{key}: {why}"
    return None


def daily_cap(config: dict, created_at: str, now: Optional[datetime] = None) -> int:
    try:
        age = ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))).days
    except ValueError:
        age = 0
    try:
        limit = int(config.get("daily_limit") or DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    return max(0, min(limit, START + STEP * max(age, 0)))


def saved(tenant_id: Optional[str] = None, sb=None) -> list[tuple[dict, dict]]:
    """(connection row, decrypted settings) for one customer, or for all."""
    from app.integrations.prod.connectors import _config
    from app.memory.paging import all_rows
    from app.memory.supabase_client import get_supabase
    sb = sb or get_supabase()

    def query():
        q = sb.table("integration_connections").select("*").eq("provider", "smtp").eq("status", "connected").order("id")
        return q.eq("tenant_id", tenant_id) if tenant_id else q
    return [(row, _config(row)) for row in all_rows(query)]


def pick(tenant_id: str, sb=None) -> tuple[bool, Optional[tuple[dict, dict]]]:
    """(has any mailbox, the one to send from or None when all are at today's limit). Blocking."""
    from app.integrations.prod.email_outreach import _get_daily_sent
    boxes = saved(tenant_id, sb)
    # shortcut: two sends at the same moment can pass a limit by one; count inside the database if that matters.
    room = [(daily_cap(c, r.get("created_at")) - _get_daily_sent(f"smtp:{r['id']}"), r["id"], (r, c)) for r, c in boxes]
    best = max(room, default=None, key=lambda x: x[:2])
    return bool(boxes), best[2] if best and best[0] > 0 else None
