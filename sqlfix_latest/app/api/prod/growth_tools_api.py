"""Growth: say-it-once autopilot, ideas from past wins, a form for the customer's website, referrals, public area counts."""
from __future__ import annotations

import asyncio
import hmac
import html
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.prod.booking_pages_api import link_token, page_url
from app.memory.paging import all_rows
from app.memory.supabase_client import get_supabase
from app.middleware.auth import TenantContext, assert_tenant_match, require_admin, require_tenant
from app.middleware.rate_limit import check_rate_limit_async, client_ip
from app.services.aio import aexec

logger = logging.getLogger("lead_engine.growth")
router = APIRouter(tags=["growth tools"])
MIN_AREA = 20


def _sb():
    return get_supabase()


# ---------------------------------------------------------------------------
# Say it once

# (words a customer uses, what they sell, the one line the first email says about it)
_NEEDS = (
    (r"without (?:online )?booking|no online booking", "booking", "I could not find a way to book online on your website."),
    (r"without (?:a )?website|with no website|no website", "websites", "I could not find a website for your business."),
    (r"just opened|newly opened|new business", "local_services", "I saw that you opened recently."),
    (r"\bhiring\b", "recruiting", "I saw that you are hiring."),
    (r"bad reviews|unanswered reviews|rating", "reviews", "Some of your recent reviews have no answer yet."),
)
_CUT = re.compile(r"\b(?:without|with no|no online|no website|who|that|and write|write|email|book calls|hiring|just opened)\b.*", re.I)


def plan_from_words(text: str) -> dict:
    """"find 200 roofers in Texas without online booking, write, book calls" -> what would be searched and sent."""
    from app.integrations.prod.nl_search import parse_order
    count = re.search(r"\b(\d{1,5})\b", text)
    found = parse_order(_CUT.sub("", text).strip(" ,."))
    offer, line = next(((o, s) for pattern, o, s in _NEEDS if re.search(pattern, text, re.I)), ("", ""))
    return {"vertical": found["vertical"], "city": found["city"], "region": found["region"], "country": found["country"],
            "count": int(count.group(1)) if count else 100, "offer_category": offer, "opening": line}


def emails(plan: dict, description: str, booking: str) -> list[dict]:
    ask = "You can pick a time here: {{booking_link}}" if booking else "Would a short call this week be useful?"
    hello = "<p>Hello {{company}} team,</p>"
    return [
        {"subject": "{{company}}: a quick question", "delay_days": 0,
         "body_html": f"{hello}<p>{html.escape(plan['opening'])}</p><p>{html.escape(description)}</p><p>{ask}</p>"},
        {"subject": "Following up", "delay_days": 4,
         "body_html": f"{hello}<p>I wrote a few days ago and wanted to check it reached you.</p><p>{ask}</p>"},
    ]


class Say(BaseModel):
    text: str = Field(min_length=5, max_length=300)
    offer_category: str = Field(default="", max_length=40)  # chosen by hand when the sentence does not say it


def _draft(tenant_id: str, text: str, offer: str = "") -> dict:
    from app.integrations.prod import offers, outreach_compliance
    from app.integrations.prod.email_outreach import booking_link
    plan = plan_from_words(text)
    if offer:
        plan["offer_category"] = offer
    if not plan["vertical"] or not (plan["city"] or plan["region"]):
        raise HTTPException(422, "Say what kind of business and where, for example: 100 roofers in Texas without online booking")
    if not offers.needs_of(plan["offer_category"]):
        return {**plan, "needs_offer": True, "offers": {k: v[0] for k, v in offers.OFFERS.items() if v[1]}, "emails": []}
    profile = outreach_compliance.outreach_profile(tenant_id)
    missing = [k for k in outreach_compliance.REQUIRED if not profile[k]]
    plan["opening"] = plan["opening"] or "I noticed something on your online listing that I can help with."
    return {**plan, "needs_offer": False, "missing_profile": missing, "emails": emails(plan, profile.get("product_description") or "", booking_link(tenant_id)),
            "per_day": min(plan["count"], 25)}


@router.post("/crm/{tenant_id}/growth/say")
async def say(tenant_id: UUID, body: Say, ctx: TenantContext = Depends(require_admin)):
    assert_tenant_match(ctx, tenant_id)
    return await asyncio.to_thread(_draft, str(tenant_id), body.text, body.offer_category)


@router.post("/crm/{tenant_id}/growth/say/approve")
async def approve(tenant_id: UUID, body: Say, ctx: TenantContext = Depends(require_admin)):
    """One approval starts it: the audience, the two emails and a campaign that runs by itself until paused."""
    assert_tenant_match(ctx, tenant_id)
    from app.integrations.prod import sequences
    from app.integrations.prod.autonomous_campaigns import CampaignValidationError, create_campaign, update_campaign
    tid = str(tenant_id)
    plan = await asyncio.to_thread(_draft, tid, body.text, body.offer_category)
    if plan["needs_offer"]:
        raise HTTPException(422, "Choose what you sell")
    if plan["missing_profile"]:
        raise HTTPException(409, "Fill in your sender name, address and what you sell under Settings first")
    place = ", ".join(p for p in (plan["city"], plan["region"]) if p)
    name = f"{plan['vertical'].title()} in {place}"[:110]
    icp = (await aexec(_sb().table("icp_profiles").insert({"tenant_id": tid, "name": name, "vertical": plan["vertical"], "geo": [place],
                                                           "offer_category": plan["offer_category"], "require_need": True}))).data[0]
    sequence = await sequences.create_sequence(tid, name, plan["emails"])
    if not sequence.get("ok"):
        raise HTTPException(500, "Could not save the emails")
    try:
        campaign = await asyncio.to_thread(create_campaign, tenant_id=tid, name=name, icp_id=icp["id"], sequence_id=sequence["id"], locations=[place],
                                           daily_new_lead_limit=plan["per_day"], daily_email_limit=plan["per_day"], max_active_enrollments=plan["count"],
                                           generate_ai_copy=False, auto_send=True, created_by=ctx.email or "autopilot")
        await asyncio.to_thread(update_campaign, campaign["id"], tenant_id=tid, status="active")
    except CampaignValidationError as exc:
        raise HTTPException(409, exc.code.replace("_", " ")) from None
    return {"ok": True, "campaign_id": campaign["id"], "name": name}


# ---------------------------------------------------------------------------
# Ideas from past work

def ideas_for(tenant_id: str) -> dict:
    """More like the wins, new businesses there this month, and people worth writing to again. Blocking."""
    sb = _sb()
    won = sb.table("lead_assignments").select("id,lead_id").eq("tenant_id", tenant_id).eq("stage_slug", "won").limit(200).execute().data or []
    deals = sb.table("deals").select("source_assignment_id").eq("tenant_id", tenant_id).eq("status", "won").limit(200).execute().data or []
    extra = [d["source_assignment_id"] for d in deals if d.get("source_assignment_id")]
    if extra:
        won += sb.table("lead_assignments").select("id,lead_id").eq("tenant_id", tenant_id).in_("id", extra).execute().data or []
    ids = list({w["lead_id"] for w in won})[:200]
    leads = sb.table("leads_global").select("category,state,city").in_("id", ids).execute().data or [] if ids else []
    groups: dict[tuple, int] = {}
    for row in leads:
        if row.get("category") and row.get("state"):
            key = (row["category"].lower(), row["state"].upper())
            groups[key] = groups.get(key, 0) + 1
    month = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    like = []
    for (trade, state), wins in sorted(groups.items(), key=lambda x: -x[1])[:5]:
        new = sb.table("leads_global").select("id", count="exact").eq("state", state).ilike("category", re.sub(r"[%_\\]", " ", trade)) \
            .gte("first_discovered_at", month).limit(1).execute().count or 0
        like.append({"trade": trade, "state": state, "wins": wins, "new_this_month": new})
    quiet = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    base = lambda: sb.table("lead_assignments").select("id,lead_id,stage_slug").eq("tenant_id", tenant_id)  # noqa: E731
    again = base().eq("stage_slug", "lost").limit(25).execute().data or []
    again += base().lt("last_contacted_at", quiet).is_("last_replied_at", "null").not_.in_("stage_slug", ["won", "lost"]).limit(25).execute().data or []
    names = {}
    if again:
        names = {g["id"]: g.get("name") for g in sb.table("leads_global").select("id,name").in_("id", [a["lead_id"] for a in again]).execute().data or []}
    return {"like_wins": like, "win_back": [{"assignment_id": a["id"], "name": names.get(a["lead_id"]) or "Unnamed",
                                             "why": "Marked lost" if a.get("stage_slug") == "lost" else "No answer for 90 days"} for a in again]}


@router.get("/crm/{tenant_id}/growth/ideas")
async def ideas(tenant_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    return await asyncio.to_thread(ideas_for, str(tenant_id))


# ---------------------------------------------------------------------------
# A form for the customer's own website

def form_token(tenant_id: str) -> str:
    rows = _sb().table("tenants").select("form_link_version").eq("id", tenant_id).limit(1).execute().data or []
    return f"{UUID(tenant_id).hex}-{link_token(tenant_id, 'form', (rows[0] if rows else {}).get('form_link_version'))}"


async def _form_tenant(token: str) -> dict:
    hex_id, _, signature = token.partition("-")
    try:
        tid = str(UUID(hex_id))
    except ValueError:
        raise HTTPException(404, "Not found") from None
    rows = (await aexec(_sb().table("tenants").select("id,name,brand_name,status,form_link_version").eq("id", tid).limit(1))).data or []
    version = rows[0].get("form_link_version") if rows else None
    if not hmac.compare_digest(link_token(tid, "form", version).encode(), signature.encode()) or not rows or rows[0].get("status") != "active":
        raise HTTPException(404, "Not found")
    return rows[0]


@router.get("/crm/{tenant_id}/growth/form")
async def form_link(tenant_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    token = await asyncio.to_thread(form_token, str(tenant_id))
    return {"url": page_url(f"/f/{token}"), "path": f"/f/{token}"}


@router.get("/public/form/{token}")
async def public_form(token: str, request: Request):
    await check_rate_limit_async(client_ip(request), "public_form_read", 120, 3600)
    row = await _form_tenant(token)
    return {"business": row.get("brand_name") or row.get("name") or ""}


class Enquiry(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=5, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    phone: str = Field(default="", max_length=40)
    message: str = Field(min_length=1, max_length=2000)
    website: str = Field(default="", max_length=200)  # a box no person sees


@router.post("/public/form/{token}")
async def send_enquiry(token: str, body: Enquiry, request: Request):
    """Saved as this customer's own contact. It never goes into the shared list of businesses."""
    await check_rate_limit_async(client_ip(request), "public_form", 5, 3600)
    row = await _form_tenant(token)
    tid = row["id"]
    await check_rate_limit_async(tid, "public_form_all", 200, 3600)
    if body.website:
        return {"ok": True}
    email = body.email.strip().lower()
    found = (await aexec(_sb().table("contacts").select("id").eq("tenant_id", tid).eq("email", email).limit(1))).data or []
    contact = found[0] if found else (await aexec(_sb().table("contacts").insert(
        {"tenant_id": tid, "full_name": body.name.strip(), "email": email, "phone": body.phone.strip() or None, "source": "website_form", "tags": ["website"]}))).data[0]
    await aexec(_sb().table("activities").insert({"tenant_id": tid, "contact_id": contact["id"], "activity_type": "note", "direction": "inbound",
                                                  "subject": "Message from your website (sender not confirmed)", "body": body.message.strip()}))
    try:
        from app.integrations.prod.notifications import notify_sync
        await asyncio.to_thread(notify_sync, scope="tenant", tenant_id=tid, kind="website_enquiry", severity="info",
                                title="New message from your website", body=f"{body.name.strip()} ({email})", link="/contacts")
    except Exception as exc:
        logger.warning("enquiry notice not sent: %s", type(exc).__name__)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Referrals

def reward_leads() -> int:
    return max(0, int(os.getenv("LEADX_REFERRAL_LEADS", "50") or 0))


@router.get("/crm/{tenant_id}/growth/referral")
async def referral(tenant_id: UUID, ctx: TenantContext = Depends(require_admin)):
    assert_tenant_match(ctx, tenant_id)
    rows = (await aexec(_sb().table("tenants").select("id,referral_rewarded_at").eq("referred_by", str(tenant_id)).limit(1000))).data or []
    return {"path": f"/?ref={tenant_id.hex}", "url": page_url(f"/?ref={tenant_id.hex}"), "signed_up": len(rows),
            "rewarded": sum(1 for r in rows if r.get("referral_rewarded_at")), "reward": reward_leads()}


def reward_referrals(now: Optional[datetime] = None) -> int:
    """Leads for whoever brought a customer who now pays and is past the first two weeks. Once per customer. Blocking."""
    from app.core.plans import normalize_plan
    amount = reward_leads()
    if not amount:
        return 0
    old = ((now or datetime.now(timezone.utc)) - timedelta(days=14)).isoformat()
    done = 0
    for t in all_rows(lambda: _sb().table("tenants").select("id,referred_by,plan,billing_status").not_.is_("referred_by", "null")
                      .is_("referral_rewarded_at", "null").eq("billing_status", "active").lt("created_at", old).order("id")):
        if normalize_plan(t.get("plan")) == "free":
            continue
        # The payment reference makes a second run add nothing.
        _sb().rpc("leadx_add_lead_pack", {"p_tenant_id": t["referred_by"], "p_payment_ref": f"referral:{t['id']}", "p_kind": "verified",
                                          "p_leads": amount, "p_amount": 0, "p_currency": "USD"}).execute()
        _sb().table("tenants").update({"referral_rewarded_at": datetime.now(timezone.utc).isoformat()}).eq("id", t["id"]).execute()
        done += 1
    return done


# ---------------------------------------------------------------------------
# Public pages: how many businesses of a trade are saved in a town

_areas: Optional[tuple[float, list]] = None


@router.get("/public/areas")
async def areas(request: Request):
    global _areas
    await check_rate_limit_async(client_ip(request), "public_areas", 6000, 3600)  # the portal asks for every visitor from one address
    if _areas is None or time.monotonic() - _areas[0] > 3600:
        rows = (await aexec(_sb().rpc("leadx_area_counts", {"p_min": MIN_AREA}))).data or []
        _areas = (time.monotonic(), rows)
    return {"areas": _areas[1]}
