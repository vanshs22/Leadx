"""What a bulk or automatic order owes the customer's other tools: CRM and webhook push, automations, the "ready" alert.

A portal assignment (quality.assign_lead) does this one lead at a time. Bulk delivery is a database function, so it happens here."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import time
from typing import Any

from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.order_delivery")
CHUNK = 100
GIVE_UP_AFTER = 5  # a CRM that refuses this many in a row is refusing all of them


def _sb():
    return get_supabase()


def _wanted(tenant_id: str) -> tuple[bool, bool]:
    from app.integrations.prod.outbound_sync import connected_push_providers
    events = _sb().table("workflow_definitions").select("id").eq("tenant_id", tenant_id).eq("enabled", True) \
        .eq("trigger_type", "lead.assigned").limit(1).execute().data
    return bool(connected_push_providers(tenant_id)), bool(events)


def _assignments(tenant_id: str, lead_ids: list[str]) -> list[dict]:
    return _sb().table("lead_assignments").select("id,lead_id,tier").eq("tenant_id", tenant_id).in_("lead_id", lead_ids).execute().data or []


async def send(tenant_id: str, lead_ids: list[str]) -> dict[str, Any]:
    """Push these leads wherever the customer connected. Safe to repeat: a lead already sent to a provider is skipped."""
    out: dict[str, Any] = {"sent": 0, "failed": 0}
    if not lead_ids:
        return out
    push, events = await asyncio.to_thread(_wanted, tenant_id)
    if not (push or events):
        return out
    from app.integrations.prod import jobs
    from app.integrations.prod.automation_engine import try_enqueue
    from app.integrations.prod.outbound_sync import push_assignment, push_rows
    assignments = await asyncio.to_thread(_assignments, tenant_id, lead_ids)
    if push:
        try:
            await push_rows(tenant_id, assignments)  # Google Sheets, one write for the group
        except Exception as exc:  # each lead is tried again below and written to the delivery log
            logger.warning("sheet write failed: %s", type(exc).__name__)
    in_a_row = 0
    for a in assignments:
        aid = str(a["id"])
        if events:
            await asyncio.to_thread(try_enqueue, tenant_id, "lead.assigned", "assignment", aid,
                                    {"assignment_id": aid, "lead_id": str(a["lead_id"]), "tier": a.get("tier")}, f"lead-assigned:{tenant_id}:{aid}")
        if not push:
            continue
        try:
            await push_assignment(tenant_id, aid)
            out["sent"] += 1
            in_a_row = 0
        except Exception:  # push_assignment has written why in the delivery log
            out["failed"] += 1
            in_a_row += 1
            if in_a_row >= GIVE_UP_AFTER:
                return {**out, "broken": True}
            await asyncio.to_thread(jobs.enqueue, "integration.push_assignment", {"tenant_id": tenant_id, "assignment_id": aid},
                                    tenant_id=tenant_id, created_by="bulk-order", idempotency_key=f"push:{aid}")
    return out


async def updated(tenant_id: str, lead_ids: list[str]) -> None:
    """The second website read found more: tell the customer's webhook."""
    from app.integrations.prod.outbound_sync import send_update
    await send_update(tenant_id, await asyncio.to_thread(_assignments, tenant_id, lead_ids))


def _delivered(order_id: str, after: int | None, no_website: bool) -> list[dict]:
    query = _sb().table("bulk_order_items").select("lead_id,seq").eq("order_id", order_id).eq("state", "delivered")
    if after is not None:
        query = query.gt("seq", after)
    if no_website:
        query = query.is_("lead->>website", "null")
    return query.order("seq").limit(CHUNK).execute().data or []


async def run(payload: dict) -> dict:
    """Job ``bulk.out``: send ``lead_ids`` (websites just read), or walk the order's delivered leads from ``after``."""
    from app.integrations.prod import bulk_orders
    order = await asyncio.to_thread(bulk_orders._load, str(payload["order_id"]))
    if not order:
        return {"ok": True, "status": "missing"}
    ids, rows = payload.get("lead_ids"), []
    if ids is None:
        rows = await asyncio.to_thread(_delivered, order["id"], payload.get("after"), bool(payload.get("no_website")))
        ids = [r["lead_id"] for r in rows]
    got = await send(order["tenant_id"], [str(i) for i in ids if i])
    if got.get("broken"):
        from app.integrations.prod.notifications import notify_sync
        await asyncio.to_thread(notify_sync, scope="tenant", tenant_id=order["tenant_id"], kind="crm_push_failing", severity="warning",
                                title="Your CRM is not accepting leads", link="/integrations",
                                body="Check the connection, then press Send again on the order.")
    elif len(rows) == CHUNK:
        run_id, after = payload.get("run") or order["delivered"], rows[-1]["seq"]
        await asyncio.to_thread(bulk_orders._next, order, "bulk.out", f"out:{run_id}:{after}", priority=-1,
                                run=run_id, after=after, no_website=bool(payload.get("no_website")))
    return {"ok": True, **got}


def send_all(order: dict) -> None:
    """Walk every delivered lead again (the order screen's "Send again", and when website reading is switched off)."""
    from app.integrations.prod import bulk_orders
    run_id = f"again:{int(time.time())}"
    bulk_orders._next(order, "bulk.out", f"out:{run_id}", priority=-1, run=run_id)


def _admin_emails(tenant_id: str) -> list[str]:
    sb = _sb()
    members = sb.table("tenant_members").select("auth_user_id,role").eq("tenant_id", tenant_id).eq("status", "active") \
        .in_("role", ["owner", "admin"]).limit(5).execute().data or []
    emails = []
    for member in members:
        try:
            user = sb.auth.admin.get_user_by_id(member["auth_user_id"]).user
            if user and user.email:
                emails.append(user.email)
        except Exception as exc:
            logger.warning("member email unreadable: %s", type(exc).__name__)
    return emails


async def ready(payload: dict) -> dict:
    """Job ``bulk.ready``: tell the customer once that the order is complete, in the app and by email."""
    from app.integrations.prod import bulk_orders
    from app.integrations.prod.notifications import notify_sync
    order = await asyncio.to_thread(bulk_orders._load, str(payload["order_id"]))
    if not order or not order.get("delivered"):
        return {"ok": True, "status": "nothing"}
    counts = (await asyncio.to_thread(lambda: _sb().rpc("leadx_bulk_receipt", {"p_order_id": order["id"]}).execute())).data or {}
    title = f"Your {order['vertical']} leads are ready"
    body = f"{order['delivered']} leads delivered."
    shown = [f"{counts[k]} with {word}" for k, word in (("with_phone", "a phone"), ("with_email", "an email"), ("with_owner", "an owner name")) if counts.get(k)]
    if shown:
        body += f" {', '.join(shown)}."
    if counts.get("filled_in"):
        body += f" {counts['filled_in']} websites read for emails and owners."
    if order["delivered"] < order["requested"]:
        body += f" {order['requested'] - order['delivered']} fewer than you asked for; the order screen says why."
    await asyncio.to_thread(notify_sync, scope="tenant", tenant_id=order["tenant_id"], kind="order_ready", title=title, body=body,
                            link="/orders", meta={"order_id": order["id"]})
    mailed = 0
    if os.getenv("RESEND_API_KEY"):
        from app.integrations.prod.email_outreach import send_via_resend
        base = os.getenv("PUBLIC_APP_URL", "").rstrip("/")
        link = f"{base}/orders" if base else ""
        page = f"<p>{html.escape(body)}</p>" + (f'<p><a href="{html.escape(link)}">Open your orders</a></p>' if link else "")
        for email in await asyncio.to_thread(_admin_emails, order["tenant_id"]):
            mailed += bool((await send_via_resend(email, title, page, f"{body}\n{link}".strip())).get("ok"))
    return {"ok": True, "mailed": mailed}
