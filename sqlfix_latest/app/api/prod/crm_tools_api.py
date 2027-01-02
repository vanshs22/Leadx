"""CRM tools: routing rules, bulk edit, lead fields, calls and texts, the reply inbox, results by source, the summary email."""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.integrations.prod import calls, first_touch
from app.memory.paging import all_rows
from app.memory.supabase_client import get_supabase
from app.middleware.auth import TenantContext, assert_tenant_match, require_admin, require_tenant
from app.services.aio import aexec

logger = logging.getLogger("lead_engine.crm_tools")
router = APIRouter(tags=["crm tools"])
NO_CONTACT = "do not contact"


def _sb():
    return get_supabase()


def _ids(values: list[str]) -> list[str]:
    try:
        return list(dict.fromkeys(str(UUID(v)) for v in values))
    except ValueError:
        raise HTTPException(422, "Unknown lead") from None


async def _teammates(tenant_id: str) -> set[str]:
    rows = (await aexec(_sb().table("tenant_members").select("email,status,role").eq("tenant_id", tenant_id))).data or []
    return {str(r.get("email") or "").lower() for r in rows if r.get("status") == "active" and r.get("role") != "viewer"} - {""}


async def _note(tenant_id: str, assignment_id: str, lead_id: str, kind: str, title: str, body: str, actor: str, meta: Optional[dict] = None) -> None:
    """Put it on the lead's timeline. The message has already gone, so a failure here is logged and not raised."""
    try:
        actor_id: Optional[str] = str(UUID(actor))
    except ValueError:
        actor_id = None
    try:
        await aexec(_sb().table("lead_activities").insert({"tenant_id": tenant_id, "assignment_id": assignment_id, "lead_id": lead_id, "activity_type": kind,
                                                           "title": title[:200], "body": body, "meta": meta or {}, "actor_id": actor_id}))
    except Exception as exc:
        logger.warning("timeline entry not saved: %s", type(exc).__name__)


# ---------------------------------------------------------------------------
# Routing rules and the summary email

class Rule(BaseModel):
    state: str = Field(default="", max_length=40)
    city: str = Field(default="", max_length=80)
    trade: str = Field(default="", max_length=60)
    source: str = Field(default="", max_length=60)
    tier: str = Field(default="", pattern="^[ABC]?$")
    to: list[str] = Field(min_length=1, max_length=20)
    max_open: int = Field(default=0, ge=0, le=100_000)
    backup: str = Field(default="", max_length=200)


class Routing(BaseModel):
    rules: list[Rule] = Field(max_length=30)
    digest: str = Field(default="off", pattern="^(off|daily|weekly)$")


@router.get("/crm/{tenant_id}/routing")
async def get_routing(tenant_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    row = (await aexec(_sb().table("tenants").select("routing_rules,digest_frequency").eq("id", str(tenant_id)).limit(1))).data or [{}]
    return {"rules": row[0].get("routing_rules") or [], "digest": row[0].get("digest_frequency") or "off", "teammates": sorted(await _teammates(str(tenant_id)))}


@router.put("/crm/{tenant_id}/routing")
async def set_routing(tenant_id: UUID, body: Routing, ctx: TenantContext = Depends(require_admin)):
    assert_tenant_match(ctx, tenant_id)
    team = await _teammates(str(tenant_id))
    unknown = sorted({e.lower() for r in body.rules for e in [*r.to, r.backup] if e} - team)
    if unknown:
        raise HTTPException(422, f"Not an active teammate: {', '.join(unknown[:3])}")
    await aexec(_sb().table("tenants").update({"routing_rules": [r.model_dump() for r in body.rules], "digest_frequency": body.digest}).eq("id", str(tenant_id)))
    return {"ok": True}


async def send_digests(now: Optional[datetime] = None) -> int:
    """The new leads since the last summary, mailed to each owner who asked for one."""
    from app.integrations.prod.email_outreach import send_email
    from app.api.prod.booking_pages_api import page_url
    now, sent = now or datetime.now(timezone.utc), 0
    for t in all_rows(lambda: _sb().table("tenants").select("id,name,digest_frequency,digest_sent_at").neq("digest_frequency", "off").order("id")):
        every = timedelta(days=1 if t["digest_frequency"] == "daily" else 7)
        last = datetime.fromisoformat(t["digest_sent_at"]) if t.get("digest_sent_at") else now - every
        if now - last < every - timedelta(hours=1):
            continue
        await aexec(_sb().table("tenants").update({"digest_sent_at": now.isoformat()}).eq("id", t["id"]))  # first: never twice
        new = (await aexec(_sb().table("lead_assignments").select("id", count="exact").eq("tenant_id", t["id"]).gte("created_at", last.isoformat()).limit(1))).count or 0
        owners = (await aexec(_sb().table("tenant_members").select("email").eq("tenant_id", t["id"]).eq("role", "owner").eq("status", "active"))).data or []
        likes = []
        if new and owners:
            from app.api.prod.growth_tools_api import ideas_for
            try:  # territory alert: what is new where they win
                likes = (await asyncio.to_thread(ideas_for, t["id"]))["like_wins"]
            except Exception as exc:
                logger.warning("territory alert skipped: %s", type(exc).__name__)
        for o in owners if new else []:
            text = f"{new} new leads for {t.get('name') or 'your workspace'} since {last:%d %B}. {page_url('/leads')}"
            text += "".join(f"\n{x['new_this_month']} new {x['trade']} businesses in {x['state']} this month, where you have won before."
                            for x in likes if x["new_this_month"])
            try:
                await send_email(o["email"], f"{new} new leads", f"<p>{html.escape(text)}</p>".replace("\n", "<br>"), text)
                sent += 1
            except Exception as exc:
                logger.warning("digest not sent: %s", type(exc).__name__)
    return sent


# ---------------------------------------------------------------------------
# Bulk edit and lead fields

class BulkChange(BaseModel):
    assignment_ids: list[str] = Field(min_length=1, max_length=500)
    assigned_to: Optional[str] = Field(default=None, max_length=200)
    priority: Optional[str] = Field(default=None, pattern="^(low|medium|high|urgent)$")
    add_tag: Optional[str] = Field(default=None, min_length=1, max_length=40)


@router.post("/crm/{tenant_id}/leads/bulk-update")
async def bulk_update(tenant_id: UUID, body: BulkChange, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    tid, ids = str(tenant_id), _ids(body.assignment_ids)
    change: dict = {}
    if body.assigned_to is not None:
        who = body.assigned_to.strip().lower()
        if who and who not in await _teammates(tid):
            raise HTTPException(422, "Not an active teammate")
        change["assigned_to"] = who or None
    if body.priority:
        change["priority"] = body.priority
    if not change and not body.add_tag:
        raise HTTPException(422, "Nothing to change")
    done = 0
    for start in range(0, len(ids), 100):
        part = ids[start:start + 100]
        if change:
            done = done + len((await aexec(_sb().table("lead_assignments").update(change).eq("tenant_id", tid).in_("id", part))).data or [])
        if body.add_tag:
            rows = (await aexec(_sb().table("lead_assignments").select("id,tags").eq("tenant_id", tid).in_("id", part))).data or []
            for row in rows:
                if body.add_tag not in (row.get("tags") or []):
                    await aexec(_sb().table("lead_assignments").update({"tags": [*(row.get("tags") or []), body.add_tag]}).eq("id", row["id"]).eq("tenant_id", tid))
            done = max(done, start + len(rows))
    return {"ok": True, "updated": done}


class FieldDef(BaseModel):
    label: str = Field(min_length=1, max_length=40)
    field_type: str = Field(default="text", pattern="^(text|number|date|select|bool)$")
    options: list[str] = Field(default_factory=list, max_length=30)


@router.get("/crm/{tenant_id}/lead-fields")
async def lead_fields(tenant_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    rows = (await aexec(_sb().table("custom_field_defs").select("id,field_key,label,field_type,options").eq("tenant_id", str(tenant_id))
                        .eq("entity_type", "lead").order("position").order("created_at"))).data or []
    return {"fields": rows}


@router.post("/crm/{tenant_id}/lead-fields")
async def add_lead_field(tenant_id: UUID, body: FieldDef, ctx: TenantContext = Depends(require_admin)):
    assert_tenant_match(ctx, tenant_id)
    key = re.sub(r"[^a-z0-9]+", "_", body.label.lower()).strip("_")
    if not key:
        raise HTTPException(422, "Use letters or numbers in the name")
    have = (await lead_fields(tenant_id, ctx))["fields"]
    if len(have) >= 40 or any(f["field_key"] == key for f in have):
        raise HTTPException(422, "That field exists already, or there are forty")
    await aexec(_sb().table("custom_field_defs").insert({"tenant_id": str(tenant_id), "entity_type": "lead", "field_key": key, "label": body.label,
                                                         "field_type": body.field_type, "options": body.options, "position": len(have)}))
    return {"ok": True, "field_key": key}


@router.delete("/crm/{tenant_id}/lead-fields/{field_id}")
async def remove_lead_field(tenant_id: UUID, field_id: UUID, ctx: TenantContext = Depends(require_admin)):
    """Takes the field off the form. Values already saved on leads stay there."""
    assert_tenant_match(ctx, tenant_id)
    await aexec(_sb().table("custom_field_defs").delete().eq("tenant_id", str(tenant_id)).eq("id", str(field_id)).eq("entity_type", "lead"))
    return {"ok": True}


# ---------------------------------------------------------------------------
# Text, WhatsApp, call

class Message(BaseModel):
    channel: str = Field(pattern="^(sms|whatsapp|call)$")
    body: str = Field(default="", max_length=1000)


@router.post("/crm/{tenant_id}/leads/{assignment_id}/message")
async def message_lead(tenant_id: UUID, assignment_id: UUID, body: Message, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    from app.integrations.prod import connectors
    from app.middleware.rate_limit import check_rate_limit_async
    tid, aid = str(tenant_id), str(assignment_id)
    if body.channel != "call" and not body.body.strip():
        raise HTTPException(422, "Write the message first")
    await check_rate_limit_async(tid, "message_lead", 100, 3600)
    mine = (await aexec(_sb().table("lead_assignments").select("lead_id,tags").eq("id", aid).eq("tenant_id", tid).limit(1))).data or []
    if not mine:
        raise HTTPException(404, "Lead not found")
    if NO_CONTACT in [str(t).lower() for t in mine[0].get("tags") or []]:
        raise HTTPException(409, "This lead is marked do not contact")
    lead = (await aexec(_sb().table("leads_global").select("phone_e164,state,raw_data").eq("id", mine[0]["lead_id"]).limit(1))).data[0]
    if why := calls.too_late(lead.get("state") or "", (lead.get("raw_data") or {}).get("country") or ""):
        raise HTTPException(409, why)
    row = await asyncio.to_thread(connectors.select_connection, tid, "twilio")
    if not row:
        raise HTTPException(409, "Connect Twilio first, under Settings, Integrations")
    try:
        sid = await asyncio.to_thread(first_touch.send_from_account, connectors._config(row), body.channel, lead.get("phone_e164") or "", body.body.strip())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    title = {"sms": "Text sent", "whatsapp": "WhatsApp sent", "call": "Call started"}[body.channel]
    await _note(tid, aid, mine[0]["lead_id"], "call" if body.channel == "call" else "note", title, body.body.strip(), ctx.user_id, {"twilio_sid": sid})
    return {"ok": True, "title": title}


# ---------------------------------------------------------------------------
# The reply inbox

class ReplyState(BaseModel):
    snooze_days: Optional[int] = Field(default=None, ge=0, le=90)
    assigned_to: Optional[str] = Field(default=None, max_length=200)
    done: Optional[bool] = None


class ReplyText(BaseModel):
    body: str = Field(min_length=1, max_length=5000)


async def _reply(tenant_id: str, reply_id: UUID) -> dict:
    rows = (await aexec(_sb().table("email_replies").select("*").eq("id", str(reply_id)).eq("tenant_id", tenant_id).limit(1))).data or []
    if not rows:
        raise HTTPException(404, "Reply not found")
    return rows[0]


async def _keep(row: dict, **changes) -> None:
    await aexec(_sb().table("email_replies").update({"metadata": {**(row.get("metadata") or {}), **changes}}).eq("id", row["id"]).eq("tenant_id", row["tenant_id"]))


@router.patch("/crm/{tenant_id}/replies/{reply_id}")
async def set_reply(tenant_id: UUID, reply_id: UUID, body: ReplyState, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    row = await _reply(str(tenant_id), reply_id)
    changes: dict = {}
    if body.snooze_days is not None:
        changes["snoozed_until"] = (datetime.now(timezone.utc) + timedelta(days=body.snooze_days)).isoformat() if body.snooze_days else None
    if body.assigned_to is not None:
        who = body.assigned_to.strip().lower()
        if who and who not in await _teammates(str(tenant_id)):
            raise HTTPException(422, "Not an active teammate")
        changes["assigned_to"] = who or None
    if body.done is not None:
        changes["done"] = body.done
    await _keep(row, **changes)
    return {"ok": True}


@router.post("/crm/{tenant_id}/replies/{reply_id}/send")
async def answer_reply(tenant_id: UUID, reply_id: UUID, body: ReplyText, ctx: TenantContext = Depends(require_tenant)):
    """One answer to one person who wrote to you, in the same conversation, from the mailbox they wrote to."""
    assert_tenant_match(ctx, tenant_id)
    from app.integrations.prod import email_outreach, mailboxes
    from app.middleware.rate_limit import check_rate_limit_async
    tid = str(tenant_id)
    await check_rate_limit_async(tid, "answer_reply", 100, 3600)
    row = await _reply(tid, reply_id)
    meta, to = row.get("metadata") or {}, str(row.get("from_email") or "")
    if row.get("category") == "opt_out" or await email_outreach.is_email_opted_out(tid, to):
        raise HTTPException(409, "This person asked not to be emailed")
    if meta.get("answered_at"):
        raise HTTPException(409, "This reply was already answered")
    now = datetime.now(timezone.utc).isoformat()
    # Claimed first and only if still unanswered: two clicks at the same moment must not send twice.
    claimed = (await aexec(_sb().table("email_replies").update({"metadata": {**meta, "answered_at": now, "done": True}})
                           .eq("id", row["id"]).eq("tenant_id", tid).is_("metadata->>answered_at", "null"))).data
    if not claimed:
        raise HTTPException(409, "This reply was already answered")
    subject = "Re: " + re.sub(r"^\s*re:\s*", "", str(row.get("subject") or ""), flags=re.I)
    markup = "<p>" + html.escape(body.body.strip()).replace("\n", "<br>") + "</p>"
    headers = {"In-Reply-To": row["message_id"], "References": row["message_id"]} if row.get("message_id") else None
    boxes = await asyncio.to_thread(mailboxes.saved, tid)
    box = next((cfg for _, cfg in boxes if str(cfg.get("from_email") or "").lower() == meta.get("to")), None)
    if box:
        result = await asyncio.to_thread(email_outreach.send_via_smtp_sync, to, subject, markup, body.body.strip(), None, None, None, headers, box)
    else:
        result = await email_outreach.send_for_tenant(tid, to, subject, markup, body.body.strip(), extra_headers=headers,
                                                      reply_to=email_outreach.reply_address(tid))  # their next answer comes back here too
    if not (result.get("ok") or result.get("uncertain")):
        await _keep(row, answered_at=None, done=False)
        raise HTTPException(422, f"Not sent: {str(result.get('error') or 'the mail server refused it')[:200]}")
    if row.get("assignment_id"):
        lead = (await aexec(_sb().table("lead_assignments").select("lead_id").eq("id", row["assignment_id"]).eq("tenant_id", tid).limit(1))).data or [{}]
        await _note(tid, row["assignment_id"], lead[0].get("lead_id"), "email", f"Answered: {subject}", body.body.strip(), ctx.user_id)
    return {"ok": True, "sent": bool(result.get("ok")), "message": "Sent" if result.get("ok") else "Handed to the mail server, but it did not confirm"}


# ---------------------------------------------------------------------------
# Results by where the lead came from

@router.get("/crm/{tenant_id}/reports/by-source")
async def by_source(tenant_id: UUID, days: int = 90, ctx: TenantContext = Depends(require_tenant)):
    """Leads, replies, meetings, wins and won value for each source, for leads delivered in the last days."""
    assert_tenant_match(ctx, tenant_id)
    tid = str(tenant_id)
    since = (datetime.now(timezone.utc) - timedelta(days=min(max(days, 1), 730))).isoformat()

    def read() -> list[dict]:
        rows = list(all_rows(lambda: _sb().table("lead_assignments").select("id,lead_id,stage_slug,last_replied_at").eq("tenant_id", tid).gte("created_at", since).order("id")))
        source, ids = {}, [r["lead_id"] for r in rows]
        for i in range(0, len(ids), 200):
            source |= {x["id"]: x.get("source") for x in _sb().table("leads_global").select("id,source").in_("id", ids[i:i + 200]).execute().data or []}
        met = {r["assignment_id"] for r in all_rows(lambda: _sb().table("lead_activities").select("id,assignment_id").eq("tenant_id", tid).eq("activity_type", "meeting")
                                                    .gte("created_at", since).order("id"))}
        won: dict = {}
        for d in all_rows(lambda: _sb().table("deals").select("id,source_assignment_id,value,status").eq("tenant_id", tid).eq("status", "won").order("id")):
            won[d.get("source_assignment_id")] = won.get(d.get("source_assignment_id"), 0) + float(d.get("value") or 0)
        out: dict[str, dict] = {}
        for r in rows:
            line = out.setdefault(source.get(r["lead_id"]) or "unknown", {"leads": 0, "replied": 0, "meetings": 0, "won": 0, "revenue": 0.0})
            line["leads"] += 1
            line["replied"] += bool(r.get("last_replied_at"))
            line["meetings"] += r["id"] in met
            line["won"] += r["id"] in won or r.get("stage_slug") == "won"
            line["revenue"] += won.get(r["id"], 0)
        return sorted(({"source": k, **v} for k, v in out.items()), key=lambda x: -x["leads"])

    return {"days": days, "sources": await asyncio.to_thread(read)}
