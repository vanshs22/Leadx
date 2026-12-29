"""
Owner and company details from LinkedIn pages, as public search results show them.

LinkedIn itself is never requested: it forbids automated reading, so only the title and snippet a search engine
returns are used. Needs a search service (SEARXNG_URL or a Serper key).
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Optional

from app.integrations.prod.field_extract import is_plausible_person

logger = logging.getLogger("lead_engine.linkedin")

LINKEDIN_COMPANY_RE = re.compile(
    r"https?://(?:www\.)?linkedin\.com/company/([a-zA-Z0-9\-_%]+)/?",
    re.I,
)
_OWNS = r"owner|co-?founder|founder|ceo|managing director|managing partner|president|principal|proprietor"
_RUNS = r"general manager|practice manager|clinic manager|spa director|director|manager"
# a company name as written, legal form aside, and nothing after it that would make it a longer name
_AFTER = r"(?:[\s,]+(?:ltd|llc|llp|inc|plc|limited)\b)?\.?(?=\s*(?:$|[|·,.;:()\u2013\u2014-]|\s(?:in|and|for|since)\b))"


def _named(company: str) -> str:
    words = re.findall(r"[^\W_]+", company or "")
    while words and words[-1].lower() in {"ltd", "llc", "llp", "inc", "plc", "limited", "co"}:
        words.pop()
    return r"\b" + r"[\W_]+".join(map(re.escape, words)) if words else ""


async def _search(query: str, num: int = 5) -> list[dict]:
    """One SearXNG page (Serper only if SearXNG is empty)."""
    from app.integrations.prod.web_search import web_search
    return await web_search(query, max_pages=1)


def _extract_company(results: list[dict], company_name: str) -> Optional[dict]:
    """The company page whose own title carries this business's name."""
    name = _named(company_name)
    for item in results:
        link = item.get("link") or ""
        if name and LINKEDIN_COMPANY_RE.search(link) and re.search(name, item.get("title") or "", re.I):
            size = re.search(r"\b(\d[\d,]*\s*(?:-|\u2013|to)\s*\d[\d,]*|\d[\d,]*\+)\s+employees", item.get("snippet") or "", re.I)
            return {"company_url": link.split("?")[0].rstrip("/"), "employees": size.group(1) if size else None}
    return None


def _extract_people(results: list[dict], company_name: str) -> list[dict]:
    """People whose headline gives a role at this business. A role at another business, or a past one, is not enough."""
    name = _named(company_name)
    if not name:
        return []
    at = re.compile(rf"(?<!former )(?<!ex-)(?<!ex )(?<!vice )(?<!vice-)\b({_OWNS}|{_RUNS})\s*(?:at\b|of\b|@|[-\u2013\u2014|,\u00b7:])?\s*{name}{_AFTER}", re.I)
    people = []
    for item in results:
        link = item.get("link") or ""
        title = item.get("title") or ""
        if "linkedin.com/in/" not in link:
            continue
        role = at.search(title) or at.search(item.get("snippet") or "")
        person = re.split(r"\s+[-\u2013\u2014|]\s+", title)[0].strip()
        if not role or not is_plausible_person(person) or re.fullmatch(name + _AFTER, person, re.I):
            continue
        people.append({"name": person[:120], "role": role.group(1), "owner": bool(re.fullmatch(_OWNS, role.group(1), re.I)),
                       "title": title[:200], "linkedin_url": link.split("?")[0].rstrip("/")})
        if len(people) >= 5:
            break
    return sorted(people, key=lambda p: not p["owner"])


async def lookup_linkedin_company(
    company_name: str,
    city: Optional[str] = None,
    website: Optional[str] = None,
    existing_linkedin: Optional[str] = None,
) -> dict[str, Any]:
    """
    Active lookup:
    1. If existing_linkedin already a company URL — keep it
    2. Serper: site:linkedin.com/company "{name}" {city}
    3. Serper: "{name}" {city} owner OR founder site:linkedin.com/in
    """
    out: dict[str, Any] = {
        "linkedin_url": None,
        "linkedin_company_id": None,
        "decision_makers": [],
        "employees": None,
        "source": None,
    }

    if existing_linkedin and LINKEDIN_COMPANY_RE.search(existing_linkedin):
        m = LINKEDIN_COMPANY_RE.search(existing_linkedin)
        out["linkedin_url"] = existing_linkedin.split("?")[0].rstrip("/")
        out["linkedin_company_id"] = m.group(1) if m else None
        out["source"] = "site_html"
    else:
        # Active company search
        loc = city or ""
        q = f'site:linkedin.com/company "{company_name}"'
        if loc:
            q += f" {loc}"
        found = _extract_company(await _search(q, num=8), company_name)
        if found:
            url = found["company_url"]
            out.update(linkedin_url=url, linkedin_company_id=LINKEDIN_COMPANY_RE.search(url).group(1),
                       employees=found["employees"], source="search_company")

    # Decision-maker people search
    loc = city or ""
    people_q = f'"{company_name}" ({loc}) (owner OR founder OR "practice manager" OR director) site:linkedin.com/in'
    people_results = await _search(people_q, num=10)
    out["decision_makers"] = _extract_people(people_results, company_name)

    return out


async def enrich_lead_linkedin(lead: dict) -> dict:
    """Add the company page, its size and the people who run the business. Safe to call always."""
    name = lead.get("name") or lead.get("company_name") or ""
    if not name or (os.getenv("LEADX_LINKEDIN_LOOKUP") or "1") == "0":
        return lead
    # Skip if we already have fresh decision makers
    if lead.get("decision_makers") and lead.get("linkedin_url"):
        return lead
    try:
        social = lead.get("social_links") if isinstance(lead.get("social_links"), dict) else {}
        data = await lookup_linkedin_company(
            company_name=name,
            city=lead.get("city"),
            website=lead.get("website"),
            existing_linkedin=social.get("linkedin") or lead.get("linkedin_url"),
        )
        raw = dict(lead.get("raw_extraction") or {})
        if data.get("linkedin_url"):
            lead["linkedin_url"] = data["linkedin_url"]
            lead["linkedin_company_id"] = data.get("linkedin_company_id")
            lead["social_links"] = {**social, "linkedin": data["linkedin_url"]}
            raw["linkedin"] = {"company_url": data["linkedin_url"], "employees": data.get("employees")}
        people = data.get("decision_makers") or []
        if people:
            lead["decision_makers"] = people
            # exports and the CRM take each person's title from raw_extraction["people"]
            raw["people"] = [*(raw.get("people") or []), *({"name": p["name"], "title": p["role"], "source": "linkedin_search",
                                                              "linkedin_url": p["linkedin_url"]} for p in people)]
            if not lead.get("owner_name") and people[0]["owner"]:
                lead["owner_name"] = people[0]["name"]
        if raw:
            lead["raw_extraction"] = raw
        lead["linkedin_source"] = data.get("source")
    except Exception as e:
        logger.warning("LinkedIn lookup failed: %s", type(e).__name__)
    return lead
