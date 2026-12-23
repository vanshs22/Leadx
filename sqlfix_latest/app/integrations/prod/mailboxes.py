"""The customer's own sending mailboxes (SMTP, optionally IMAP for replies), saved as encrypted "smtp" connections.

Cold email goes out from these when a customer has any. Each starts slowly (10 a day, 5 more each day) up to its own
limit, and the one with the most room sends next.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

DEFAULT_LIMIT, START, STEP = 30, 10, 5
# Google and Microsoft mailboxes connected by sign-in send and read through their APIs.
API = {"gmail": "gmail", "outlook": "outlook"}


def address_of(provider: str, access_token: str) -> Optional[str]:
    """The email address behind a Google or Microsoft sign-in, or None."""
    import httpx
    url = "https://gmail.googleapis.com/gmail/v1/users/me/profile" if provider == "gmail" else "https://graph.microsoft.com/v1.0/me"
    try:
        r = httpx.get(url, headers={"Authorization": f"Bearer {access_token}"}, timeout=10)
        r.raise_for_status()
        data = r.json()
        found = str(data.get("emailAddress") or data.get("mail") or data.get("userPrincipalName") or "")
        return found if "@" in found else None
    except Exception:
        return None


def send_api(box: dict, mime: bytes) -> None:
    """Hand a finished message to Gmail or Microsoft 365. Raises on refusal."""
    import base64

    import httpx
    auth = {"Authorization": f"Bearer {box['access_token']}"}
    if box["api"] == "gmail":
        r = httpx.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send", headers=auth,
                       json={"raw": base64.urlsafe_b64encode(mime).decode()}, timeout=30)
    else:
        r = httpx.post("https://graph.microsoft.com/v1.0/me/sendMail", headers={**auth, "Content-Type": "text/plain"},
                       content=base64.b64encode(mime), timeout=30)
    r.raise_for_status()


def fetch_api(box: dict, limit: int) -> list[tuple[bytes, bytes]]:
    """(id, raw message) for recent inbox mail. Nothing is marked read."""
    import httpx
    auth = {"Authorization": f"Bearer {box['access_token']}"}
    with httpx.Client(headers=auth, timeout=30) as c:
        if box["api"] == "gmail":
            base = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
            ids = [m["id"] for m in c.get(base, params={"q": "newer_than:3d in:inbox", "maxResults": limit}).raise_for_status().json().get("messages", [])]
            import base64
            return [(i.encode(), base64.urlsafe_b64decode(c.get(f"{base}/{i}", params={"format": "raw"}).raise_for_status().json()["raw"] + "==")) for i in ids]
        base = "https://graph.microsoft.com/v1.0/me"
        ids = [m["id"] for m in c.get(f"{base}/mailFolders/inbox/messages", params={"$top": limit, "$select": "id", "$orderby": "receivedDateTime desc"}).raise_for_status().json().get("value", [])]
        return [(i.encode(), c.get(f"{base}/messages/{i}/$value").raise_for_status().content) for i in ids]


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
        q = sb.table("integration_connections").select("*").in_("provider", ["smtp", *API]).eq("status", "connected").order("id")
        return q.eq("tenant_id", tenant_id) if tenant_id else q
    found = []
    for row in all_rows(query):
        cfg = _config(row)
        if row.get("provider") in API:
            if not cfg.get("from_email"):  # connected only for calendar or contacts, not as a sending mailbox
                continue
            cfg = {**cfg, "api": API[row["provider"]]}
        found.append((row, cfg))
    return found


def pick(tenant_id: str, sb=None) -> tuple[bool, Optional[tuple[dict, dict]]]:
    """(has any mailbox, the one to send from or None when all are at today's limit). Blocking."""
    from app.integrations.prod.email_outreach import _get_daily_sent
    boxes = saved(tenant_id, sb)
    # shortcut: two sends at the same moment can pass a limit by one; count inside the database if that matters.
    room = [(daily_cap(c, r.get("created_at")) - _get_daily_sent(f"smtp:{r['id']}"), r["id"], (r, c)) for r, c in boxes]
    best = max(room, default=None, key=lambda x: x[:2])
    return bool(boxes), best[2] if best and best[0] > 0 else None
