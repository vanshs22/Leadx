"""What a customer sells, and the needs that make a business worth their call.

One table for the search, growth and order screens (their ``lib/offers.ts`` lists the same keys)."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("lead_engine.offers")

OFFERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "websites": ("Websites", ("no_website", "slow_or_broken_site", "missing_page_basics")),
    "booking": ("Booking, chat or phone answering", ("no_online_booking", "hiring_front_desk")),
    "seo_ads": ("SEO and ads", ("missing_page_basics", "ads_without_capture", "slow_or_broken_site")),
    "local_services": ("Payments, insurance, accounting, supplies, cleaning", ("new_business", "permit_or_expansion")),
    "recruiting": ("Recruiting, HR, training", ("hiring", "hiring_front_desk", "hiring_marketing", "hiring_sales")),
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
