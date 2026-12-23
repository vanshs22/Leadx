"""
Concrete providers for the waterfall engine, wrapping LeadX's existing collectors.

Each provider is cheap-first and degrades to "miss" on any failure; the engine never
depends on any single vendor. Third-party paid vendors (Hunter/Apollo/PDL/etc.) plug in
by adding a Provider with the same signature - keys come from the existing key_pool.
"""
from __future__ import annotations

import re
from typing import Optional

from app.integrations.prod.waterfall import Provider, default_providers


def _domain(lead: dict) -> str:
    w = str(lead.get("website") or "").lower()
    m = re.search(r"^(?:https?://)?(?:www\.)?([^/:?#]+)", w)
    return m.group(1) if m else ""


def _scrape_factory():
    memo: dict[str, dict] = {}   # one scrape per website per request, shared by email/phone/owner fields

    async def website_scrape(lead: dict, fld: str) -> Optional[dict]:
        site = lead.get("website")
        if not site:
            return None
        if site not in memo:
            from app.integrations.prod.enricher import enrich_one
            memo[site] = await enrich_one(site, company_name=lead.get("name"), city=lead.get("city"))
        e = memo[site]
        if fld == "email" and e.get("email"):
            return {"value": e["email"], "confidence": 0.75 if e.get("email_valid") else 0.5, "source_url": site}
        if fld == "phone" and e.get("phone_from_web"):
            return {"value": e["phone_from_web"], "confidence": 0.65, "source_url": site}
        if fld == "owner_name" and e.get("owner_name"):
            return {"value": e["owner_name"], "confidence": 0.6, "source_url": site}
        if fld == "linkedin_url" and (e.get("social_links") or {}).get("linkedin"):
            return {"value": e["social_links"]["linkedin"], "confidence": 0.7, "source_url": site}
        return None
    return website_scrape


async def website_guess(lead: dict, fld: str) -> Optional[dict]:
    """Free: probe likely domains for a business that has no website; accept only if the page proves identity."""
    if fld != "website" or lead.get("website"):
        return None
    from app.integrations.prod.website_finder import find_website
    got = await find_website(str(lead.get("name") or ""), str(lead.get("city") or ""), str(lead.get("phone") or lead.get("phone_e164") or ""))
    return {"value": got["website"], "confidence": got["confidence"], "source_url": got["website"]} if got else None


async def linkedin_lookup(lead: dict, fld: str) -> Optional[dict]:
    from app.integrations.prod.linkedin_lookup import enrich_lead_linkedin
    got = await enrich_lead_linkedin(dict(lead))
    if fld == "linkedin_url" and got.get("linkedin_url"):
        return {"value": got["linkedin_url"], "confidence": 0.7}
    if fld == "owner_name" and got.get("owner_name"):
        return {"value": got["owner_name"], "confidence": 0.6}
    return None


# how a company writes addresses, from (first, last)
_PATTERNS = (lambda f, l: f"{f}.{l}", lambda f, l: f"{f}{l}", lambda f, l: f"{f}_{l}", lambda f, l: f"{f[0]}{l}",
             lambda f, l: f"{f[0]}.{l}", lambda f, l: f"{f}{l[0]}", lambda f, l: f, lambda f, l: l)


def _first_last(name: str) -> Optional[tuple[str, str]]:
    parts = [re.sub(r"[^a-z]", "", x) for x in str(name or "").lower().split()]
    parts = [x for x in parts if x and x != "dr"]
    return (parts[0], parts[-1]) if len(parts) >= 2 else None


async def email_pattern_guess(lead: dict, fld: str) -> Optional[dict]:
    """The owner's address in the format a colleague's address on this domain already uses, else first.last.
    Only if the domain has working mail. LOW confidence: it never auto-accepts, only ranks or flags for verification."""
    name, dom = _first_last(lead.get("owner_name")), _domain(lead)
    if fld != "email" or not name or not dom:
        return None
    pattern, confidence = _PATTERNS[0], 0.4
    for p in (lead.get("raw_extraction") or {}).get("people") or []:
        other, (local, _, host) = _first_last(p.get("name")), str(p.get("email") or "").lower().partition("@")
        match = next((rule for rule in _PATTERNS if other and host == dom and rule(*other) == local), None)
        if match:
            pattern, confidence = match, 0.55
            break
    cand = f"{pattern(*name)}@{dom}"
    from app.integrations.prod.verify import email_has_mx
    if not await email_has_mx(cand):
        return None
    return {"value": cand, "confidence": confidence}


def build_providers() -> list[Provider]:
    return default_providers([
        Provider("website_guess", website_guess, ("website",), cost=0.2, timeout_s=40, prior_hit_rate=0.3),
        Provider("website_scrape", _scrape_factory(), ("email", "phone", "owner_name", "linkedin_url"), cost=1.0, timeout_s=25, prior_hit_rate=0.45),
        Provider("linkedin_lookup", linkedin_lookup, ("linkedin_url", "owner_name"), cost=2.0, timeout_s=25, prior_hit_rate=0.25),
        Provider("email_pattern_guess", email_pattern_guess, ("email",), cost=0.5, timeout_s=10, prior_hit_rate=0.2),
    ])
