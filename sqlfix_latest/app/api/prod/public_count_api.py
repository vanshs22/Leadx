"""Free public tools: how many businesses of a kind are open in a place (numbers only, never names), and a check of one website."""
from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.api.prod.bulk_orders_api import _slow
from app.middleware.rate_limit import check_rate_limit_async, client_ip

router = APIRouter(prefix="/public", tags=["public"])


@router.get("/count")
async def count(request: Request, vertical: str = Query(min_length=2, max_length=80), country: str = Query(pattern=r"^[A-Z]{2}$"),
                region: str = Query("", max_length=10, pattern=r"^[A-Za-z0-9]*$"), city: str = Query("", max_length=80)):
    from app.integrations.prod.open_data import count_country
    await check_rate_limit_async(client_ip(request), "public_count", 120, 3600)  # the page asks again every 1.5 seconds while it waits
    # A new count reads a whole country, and only two can run at once. Visitors share a small budget and never start one next to
    # another, so a place is always left for customers.
    found = await _slow("bulk_count", "public", count_country, vertical, country, region, city, per_hour=10, only_when_idle=True)
    return {"status": "counting"} if found is None else {"status": "ready", **found}


_FOUND = {
    "no_online_booking": "No online booking found on the home page",
    "slow_or_broken_site": "Not built for phones",
    "missing_page_basics": "No page title or description for search engines",
    "ads_without_capture": "Runs ads, but no booking or contact form to catch the visitor",
}


@router.get("/site-check")
async def site_check(request: Request, url: str = Query(min_length=4, max_length=200, pattern=r"^(https?://)?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+(/[^\s]*)?$")):
    """One home page, read the way we read a lead's: what a seller of websites or booking would see."""
    from app.integrations.prod import enricher
    from app.integrations.prod.local_signals import detect_site_gaps
    # This makes our server visit someone's site, so the budget is small per visitor and capped for everyone together.
    await check_rate_limit_async(client_ip(request), "public_site_check", 5, 3600)
    await check_rate_limit_async("everyone", "public_site_check_all", 200, 3600)
    website = enricher._normalize_website_url(url)
    page = await enricher.fetch_scrapling(website) if await enricher.home_allowed(website) else {}  # the fetch refuses private addresses
    html = (page.get("html") or "") if page.get("ok") else ""
    facts = enricher.site_facts(html)
    if not facts:
        return {"checked": False, "url": website}
    booking = bool(enricher._parse_content(html, website).get("has_booking"))
    gaps = detect_site_gaps({**facts, "has_website": True, "has_booking": booking, "url": website})
    return {"checked": True, "url": website, "found": [_FOUND[o.type] for o in gaps if o.type in _FOUND]}
