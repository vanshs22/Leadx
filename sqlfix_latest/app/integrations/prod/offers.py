"""What a customer sells, and the needs that make a business worth their call.

One table for the search, growth and order screens (their ``lib/offers.ts`` lists the same keys)."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.services.aio import aexec

logger = logging.getLogger("lead_engine.offers")

OFFERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "websites": ("Websites", ("no_website", "slow_or_broken_site", "missing_page_basics")),
    "booking": ("Booking, chat or phone answering", ("no_online_booking", "hiring_front_desk")),
    "seo_ads": ("SEO and ads", ("missing_page_basics", "ads_without_capture", "slow_or_broken_site")),
    "local_services": ("Payments, insurance, accounting, supplies, cleaning", ("new_business", "permit_or_expansion")),
    "recruiting": ("Recruiting, HR, training", ("hiring", "hiring_front_desk", "hiring_marketing", "hiring_sales")),
    "leads": ("Lead lists and sales tools", ("hiring_sales",)),
    "software": ("IT and software", ("tools_in_use",)),
    "reviews": ("Review management", ("review_drop", "negative_reviews_unanswered")),
    "marketing": ("Marketing agency", ("no_website", "slow_or_broken_site", "new_business", "new_website", "hiring_marketing")),
    "other": ("Something else", ()),
}


def needs_of(offer: Optional[str]) -> tuple[str, ...]:
    return OFFERS.get(str(offer or "").strip().lower(), ("", ()))[1]


def _sb():
    from app.memory.supabase_client import get_supabase
    return get_supabase()


def required_needs(icp_id: Optional[str], offer: Optional[str] = None) -> tuple[str, ...]:
    """The needs a verified lead must prove for this audience. Empty: deliver without that check."""
    if not icp_id:
        return ()
    try:
        rows = _sb().table("icp_profiles").select("*").eq("id", str(icp_id)).limit(1).execute().data or []
    except Exception as exc:
        logger.warning("audience unreadable, need not checked: %s", type(exc).__name__)
        return ()
    if not rows or rows[0].get("require_need") is False:
        return ()
    return needs_of(rows[0].get("offer_category") or offer)


def proven(lead_id: str, needs: tuple[str, ...]) -> bool:
    """A current signal of one of ``needs`` is on record for this business."""
    rows = _sb().table("lead_signals").select("expires_at").eq("lead_id", str(lead_id)).in_("signal_type", list(needs)).limit(20).execute().data or []
    now = datetime.now(timezone.utc).isoformat()
    return any(str(r.get("expires_at") or now) >= now for r in rows)


# Needs read off the website: they can be fixed at any time, so an old sighting is looked at again before it is sold.
# The others (opened, permit, hiring, reviews) are dated events.
_FROM_THE_SITE = {"no_website", "no_online_booking", "slow_or_broken_site", "missing_page_basics", "ads_without_capture"}
RECHECK_AFTER_DAYS = 7


async def still_true(tenant_id: str, lead_id: str, needs: tuple[str, ...]) -> bool:
    """False only when every sighting of these needs is from the website, over a week old, and the site now shows otherwise."""
    try:
        rows = (await aexec(_sb().table("lead_signals").select("signal_type,observed_at,expires_at").eq("lead_id", lead_id).in_("signal_type", list(needs)).limit(20))).data or []
    except Exception as exc:  # the proof itself was just found; only its age is unknown
        logger.warning("need age unreadable: %s", type(exc).__name__)
        return True
    now = datetime.now(timezone.utc)
    current = [r for r in rows if str(r.get("expires_at") or now.isoformat()) >= now.isoformat()]
    cutoff = (now - timedelta(days=RECHECK_AFTER_DAYS)).isoformat()
    if not current or any(r.get("signal_type") not in _FROM_THE_SITE or str(r.get("observed_at") or now.isoformat()) >= cutoff for r in current):
        return True
    from app.integrations.prod.qa import need_is_wrong
    try:
        # shortcut: a site that cannot be read keeps its old, dated proof; the customer sees the date
        return await asyncio.wait_for(need_is_wrong(tenant_id, lead_id, needs), 45) is not True
    except Exception as exc:
        logger.warning("old need not rechecked: %s", type(exc).__name__)
        return True


def add_proof(rows: list[dict], tenant_id: str) -> list[dict]:
    """Put on each CRM row why this business is worth contacting (dated, with where we saw it) and until when it is held."""
    ids = list({str(r["lead_id"]) for r in rows if r.get("lead_id")})
    mine = [str(r["assignment_id"]) for r in rows if r.get("assignment_id")]
    if not ids:
        return rows
    try:
        signals = _sb().table("lead_signals").select("lead_id,tenant_id,signal_type,strength,text,evidence,observed_at,expires_at").in_("lead_id", ids).limit(2000).execute().data or []
        held = _sb().table("lead_assignments").select("id,exclusive_until").eq("tenant_id", tenant_id).in_("id", mine).execute().data or [] if mine else []
    except Exception as exc:
        logger.warning("proof unreadable: %s", type(exc).__name__)
        return rows
    now = datetime.now(timezone.utc).isoformat()
    until = {str(h["id"]): h.get("exclusive_until") for h in held}
    found: dict[str, list[dict]] = {}
    for s in sorted(signals, key=lambda x: -float(x.get("strength") or 0)):
        if s.get("text") and str(s.get("expires_at") or now) >= now and str(s.get("tenant_id") or tenant_id) == tenant_id and s.get("signal_type") != "seasonal_peak":
            found.setdefault(str(s["lead_id"]), []).append({"text": s["text"], "seen": s.get("observed_at"), "url": (s.get("evidence") or {}).get("source_url")})
    for r in rows:
        r["needs"] = found.get(str(r.get("lead_id")), [])[:4]
        end = str(until.get(str(r.get("assignment_id"))) or "")
        r["held_until"] = end if end >= now else None
    return rows
