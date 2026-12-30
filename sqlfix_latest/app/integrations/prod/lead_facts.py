"""What we know about a lead, where each fact came from, and why anything is missing. Pure: turns stored rows into the lead page's view.

Labels never claim more than was checked: "mailbox_confirmed" needs a recorded mailbox check for that exact address."""
from __future__ import annotations

import re
from typing import Any, Optional

from app.integrations.prod.contact_state import VALID

_WEBSITE = {"website", "site", "jsonld", "mailto", "tel_link", "firecrawl", "archive", "commoncrawl"}
_LISTING = {"places", "google_maps", "maps", "nppes", "companies_house", "directory", "osm", "overture", "hints", "registry"}


def _label(value: str, source: str, confirmed: set[str], on_site: bool) -> str:
    base = source.lower().removeprefix("alt:").split(":")[0]
    if value.lower() in confirmed:
        return "mailbox_confirmed"
    if on_site or base in _WEBSITE:
        return "found_on_website"
    if base in _LISTING:
        return "public_listing"
    return "guess" if base in {"pattern", "guess", "inferred"} else "unknown"


# How often a value of this kind of origin is right. Stated as a fixed figure per origin, not a measurement per value.
_CONFIDENCE = {"mailbox_confirmed": 0.95, "found_on_website": 0.8, "public_listing": 0.65, "unknown": 0.4, "guess": 0.3}


def _contacts(kind: str, raw: dict, primary: Optional[str], confirmed: set[str]) -> list[dict]:
    from app.integrations.prod.contact_candidates import norm_value
    seen: dict[str, dict] = {}
    for item in (raw.get("field_evidence") or {}).get(kind + "s") or []:
        value = norm_value(kind, item.get("value"))
        if value:
            seen[value] = {"value": value, "source": "website", "page": item.get("page"), "person": item.get("person"), "general": bool(item.get("role")), "observed_at": None, "on_site": True}
    for item in raw.get(kind + "_contacts") or []:
        value = norm_value(kind, item.get("value"))
        if value and item.get("identity", True):
            row = seen.setdefault(value, {"value": value, "source": str(item.get("source") or ""), "page": None, "person": None, "general": False, "on_site": False})
            row["observed_at"] = item.get("observed_at")
    main = norm_value(kind, primary)
    if main:
        seen.setdefault(main, {"value": main, "source": "", "page": None, "person": None, "general": False, "observed_at": None, "on_site": False})
    rows = [{**{k: v for k, v in row.items() if k != "on_site"}, "primary": value == main, "label": (label := _label(value, row["source"], confirmed, row["on_site"])),
             "confidence": _CONFIDENCE[label]} for value, row in seen.items()]
    return sorted(rows, key=lambda r: not r["primary"])[:20]


def _conflicts(lead: dict, raw: dict) -> list[dict]:
    """Where the website says something else than what the lead holds. The lead's value stays; the other one is shown beside it."""
    out = []
    words = lambda name: {w for w in re.findall(r"\w+", str(name).lower()) if len(w) > 1 and w != "dr"}
    mine, theirs = lead.get("owner_name"), raw.get("owner_name")
    if mine and theirs and not (words(mine) <= words(theirs) or words(theirs) <= words(mine)):
        out.append({"field": "owner_name", "kept": mine, "other": theirs})
    site = raw.get("address_parsed") or {}
    number = re.match(r"\s*(\d+)", str(site.get("streetAddress") or ""))
    if lead.get("address") and number and number.group(1) not in re.findall(r"\d+", str(lead["address"])):
        out.append({"field": "address", "kept": lead["address"], "other": ", ".join(str(site[k]) for k in ("streetAddress", "addressLocality", "addressRegion", "postalCode") if site.get(k))})
    return out


def build_facts(lead: dict[str, Any], enrichment: Optional[dict], observations: Optional[list[dict]] = None) -> dict[str, Any]:
    enrichment = enrichment or {}
    raw = enrichment.get("raw_extraction") if isinstance(enrichment.get("raw_extraction"), dict) else {}
    confirmed = {str(o.get("contact_value") or "").lower() for o in observations or [] if str(o.get("status") or "").lower() in VALID}
    crawl = raw.get("crawl") or {}
    hours = (raw.get("business_jsonld") or {}).get("hours")
    emails = _contacts("email", raw, lead.get("email"), confirmed)
    phones = _contacts("phone", raw, lead.get("phone") or lead.get("phone_e164"), set())
    conflicts = _conflicts(lead, raw)
    for kind, rows in (("email", emails), ("phone", phones)):
        kept = next((r for r in rows if r["primary"]), None)
        site = [r for r in rows if r["page"] and not r["primary"]]
        if kept and not kept["page"] and site:  # the website was read and shows only other values
            conflicts.append({"field": kind, "kept": kept["value"], "other": site[0]["value"]})
    site_seen = raw.get("site") or {}
    have = {"email": lead.get("email"), "phone": lead.get("phone") or lead.get("phone_e164"), "owner_name": lead.get("owner_name"), "address": lead.get("address"), "hours": hours}
    return {
        "emails": emails,
        "phones": phones,
        # No email or phone here was seen on their own site or accepted by their mail server.
        "unconfirmed": not any(r["label"] in ("mailbox_confirmed", "found_on_website") for r in emails + phones),
        "website": {k: site_seen[k] for k in ("online_booking", "chat_widget", "online_payments", "tap_to_call", "has_contact_form", "mobile_friendly", "runs_ads")
                    if k in site_seen},
        "people": [{k: p.get(k) for k in ("name", "title", "email", "page")} for p in raw.get("people") or [] if p.get("name")][:40],
        "hours": [str(h) for h in hours if isinstance(h, str)][:7] if isinstance(hours, list) else [hours] if isinstance(hours, str) else [],
        "services": [str(s) for s in enrichment.get("services") or []][:20],
        "conflicts": conflicts,
        "linkedin": raw.get("linkedin") or None,
        # a value found elsewhere (listing, search) closes the gap even when the website lacked it
        "gaps": [{"field": f, "reason": r} for f, r in (raw.get("gaps") or {}).items() if not have.get(f)],
        "pages": {"read": crawl.get("pages_crawled") or 0, "failed": len(crawl.get("failed") or []), "skipped": crawl.get("skipped") or 0},
        "checked_at": enrichment.get("extracted_at"),
    }
