"""Calls booked through Cal.com: they land on the lead and the calendar, and the emails to that person stop.

Cal.com posts each booking to the workspace's own address, signed with the workspace's own secret.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from app.crm.crm_api import _log_activity
from app.integrations.prod.unsubscribe import _secret, notify_tenant
from app.memory.supabase_client import get_supabase
from app.middleware.auth import TenantContext, assert_tenant_match, require_admin, require_tenant
from app.services.aio import aexec

logger = logging.getLogger("lead_engine.bookings")
router = APIRouter(tags=["bookings"])


def _sb():
    return get_supabase()


def webhook_secret(tenant_id: str) -> str:
    """One secret per workspace, derived from the server's, so nothing needs storing."""
    try:
        key = _secret()
    except RuntimeError as exc:
        raise HTTPException(503, "Bookings are not set up on this server yet (UNSUBSCRIBE_SECRET)") from exc
    return hmac.new(key, f"cal-webhook:{tenant_id}".encode(), hashlib.sha256).hexdigest()


@router.get("/crm/{tenant_id}/booking-webhook")
def booking_webhook(tenant_id: UUID, ctx: TenantContext = Depends(require_admin)):
    assert_tenant_match(ctx, tenant_id)
    return {"path": f"/crm/webhooks/cal/{tenant_id}", "secret": webhook_secret(str(tenant_id))}


@router.get("/crm/{tenant_id}/calendar")
async def calendar(tenant_id: UUID, since: datetime | None = None, until: datetime | None = None, ctx: TenantContext = Depends(require_tenant)):
    """Booked calls and dated tasks: from yesterday on, or between since and until."""
    assert_tenant_match(ctx, tenant_id)
    query = _sb().table("lead_tasks").select("id,assignment_id,lead_id,title,description,due_at,priority").eq("tenant_id", str(tenant_id)) \
        .eq("status", "open").gte("due_at", (since or datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    if until:
        query = query.lte("due_at", until.isoformat())
    rows = (await aexec(query.order("due_at").limit(1000))).data or []
    ids = [r["lead_id"] for r in rows if r.get("lead_id")]
    names = {str(x["id"]): x.get("name") for x in ((await aexec(_sb().table("leads_global").select("id,name").in_("id", ids))).data or [] if ids else [])}
    refs = [str(r["description"])[4:] for r in rows if str(r.get("description") or "").startswith("cal:")]
    refs = [x for x in refs if _is_uuid(x)]  # our own bookings are numbered with a UUID; Cal.com's are not
    ends = {str(x["ref"]): x["ends_at"] for x in ((await aexec(_sb().table("leadx_bookings").select("ref,ends_at").eq("tenant_id", str(tenant_id)).in_("ref", refs))).data or [] if refs else [])}
    return {"items": [{"id": r["id"], "assignment_id": r.get("assignment_id"), "title": r.get("title"), "due_at": r.get("due_at"),
                       "booking": str(r.get("description") or "").startswith("cal:"), "lead": names.get(str(r.get("lead_id"))),
                       "ref": ref if (ref := str(r.get("description") or "")[4:]) in ends else None, "ends_at": ends.get(ref)} for r in rows]}


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
        return True
    except ValueError:
        return False


async def _assignments(tenant_id: str, email: str) -> list[dict]:
    """This workspace's leads that carry this address."""
    lead_ids: set[str] = set()
    for table, column in (("leads_global", "id"), ("enrichment", "lead_id")):
        lead_ids |= {str(x[column]) for x in (await aexec(_sb().table(table).select(column).eq("email", email).limit(20))).data or []}
    if not lead_ids:
        return []
    return (await aexec(_sb().table("lead_assignments").select("id,lead_id,status").eq("tenant_id", tenant_id).in_("lead_id", list(lead_ids)))).data or []


async def _booked(tenant_id: str, uid: str, old_uid: str, payload: dict) -> None:
    """A new or moved booking. Sent twice, it changes the same entry."""
    start = str(payload.get("startTime") or "")
    try:
        datetime.fromisoformat(start.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, "Booking without a start time") from None
    guest = next((a for a in payload.get("attendees") or [] if isinstance(a, dict) and a.get("email")), {})
    email = str(guest.get("email") or "").strip().lower()
    mine = await _assignments(tenant_id, email) if email else []
    lead = mine[0] if mine else {}
    title = f"Call: {str(guest.get('name') or email or 'booked meeting')[:120]}"
    old = (await aexec(_sb().table("lead_tasks").select("id,description").eq("tenant_id", tenant_id).in_("description", [f"cal:{uid}", f"cal:{old_uid or uid}"]).limit(2))).data
    if old:
        old.sort(key=lambda t: t["description"] != f"cal:{uid}")  # the booking's own entry first: an id is stored once
        await aexec(_sb().table("lead_tasks").update({"due_at": start, "description": f"cal:{uid}"}).eq("id", old[0]["id"]))
        return
    try:
        await aexec(_sb().table("lead_tasks").insert({"tenant_id": tenant_id, "assignment_id": lead.get("id"), "lead_id": lead.get("lead_id"), "title": title,
                                                      "description": f"cal:{uid}", "due_at": start, "priority": "high", "status": "open"}))
    except Exception as exc:
        if getattr(exc, "code", "") == "23505":  # the same notice arrived twice at once; the other one does the rest
            return
        raise
    stage = (await aexec(_sb().table("pipeline_stages").select("id,slug").eq("tenant_id", tenant_id).eq("slug", "qualified").limit(1))).data
    for a in mine:
        aid = str(a["id"])
        await aexec(_sb().table("email_sequence_enrollments").update({"status": "stopped_reply", "next_send_at": None})
                    .eq("assignment_id", aid).in_("status", ["active", "sending"]))
        if stage:  # only forward: a lead already further on stays there
            await aexec(_sb().table("lead_assignments").update({"stage_id": stage[0]["id"], "stage_slug": "qualified", "status": "contacted"})
                        .eq("id", aid).eq("tenant_id", tenant_id).in_("stage_slug", ["new", "contacted"]))
        await _log_activity(tenant_id, aid, a["lead_id"], "meeting", title="Call booked", body=f"{title} at {start}")
    await notify_tenant(tenant_id, f"{title} at {start}")


@router.post("/crm/webhooks/cal/{tenant_id}")
async def cal_webhook(tenant_id: UUID, request: Request):
    tid, raw = str(tenant_id), await request.body()
    if len(raw) > 200_000:
        raise HTTPException(413, "Too large")
    claimed = (request.headers.get("x-cal-signature-256") or "").encode()
    if not claimed or not hmac.compare_digest(hmac.new(webhook_secret(tid).encode(), raw, hashlib.sha256).hexdigest().encode(), claimed):
        raise HTTPException(401, "Bad signature")
    try:
        body = json.loads(raw)
        event, payload = body.get("triggerEvent"), body.get("payload") or {}
        uid = str(payload.get("uid") or "")[:200]
    except (ValueError, AttributeError):
        raise HTTPException(400, "Not a Cal.com notice") from None
    if event in ("BOOKING_CREATED", "BOOKING_RESCHEDULED") and uid:
        await _booked(tid, uid, str(payload.get("rescheduleUid") or "")[:200], payload)
    elif event == "BOOKING_CANCELLED" and uid:
        await aexec(_sb().table("lead_tasks").delete().eq("tenant_id", tid).eq("description", f"cal:{uid}"))
    return {"ok": True}
