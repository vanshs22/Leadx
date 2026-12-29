"""
Owner and company details from LinkedIn pages, as public search results show them.

LinkedIn itself is never requested: it forbids automated reading, so only the title and snippet a search engine
returns are used. Searches go to the free SearXNG service only (SEARXNG_URL), never to paid Serper.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Optional

from app.integrations.prod.field_extract import is_plausible_person

logger = logging.getLogger("lead_engine.linkedin")

LINKEDIN_COMPANY_RE = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/company/([a-zA-Z0-9\-_%]+)/?",  # also uk.linkedin.com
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
    """One free SearXNG page. No paid fallback: this runs for every lead."""
    from app.integrations.prod.web_search import searxng_search
    return await searxng_search(query, max_pages=1)


def site_company(lead: dict) -> tuple[Optional[str], bool]:
    """The company page the business's own website links to, and whether that is certain.

    ``social_urls`` is the full link. ``social_links`` keeps only the last part, which may be a person's page.
    """
    for key, certain in (("social_urls", True), ("social_links", False)):
        links = lead.get(key)
        link = str(links.get("linkedin") or "") if isinstance(links, dict) else ""
        match = LINKEDIN_COMPANY_RE.search(link)
        if match:
            return f"https://www.linkedin.com/company/{match.group(1)}", True
        if re.fullmatch(r"[\w\-%]+", link):
            return f"https://www.linkedin.com/company/{link}", certain
        if link:
            return None, False  # a person's page
    match = LINKEDIN_COMPANY_RE.search(lead.get("linkedin_url") or "")
    return (f"https://www.linkedin.com/company/{match.group(1)}", True) if match else (None, False)


def _field(label: str, text: str) -> Optional[str]:
    """``Label: value`` in a search snippet; a full stop ends it only after a whole word, so "St. Louis" stays."""
    match = re.search(rf"\b{label}\s*:\s*(.+?)(?=\s*(?:[;\u00b7|]|(?<=[a-z]{{3}})\.(?:\s|$)|$))", text, re.I)
    return match.group(1).strip()[:120] if match else None


def _extract_company(results: list[dict], company_name: str, slug: Optional[str] = None) -> Optional[dict]:
    """The result for the page ``slug``, else the company page whose own title carries this business's name."""
    name = _named(company_name)
    for item in results:
        link = LINKEDIN_COMPANY_RE.search(item.get("link") or "")
        if not link:
            continue
        if not (link.group(1).lower() == slug.lower() if slug else name and re.search(name, item.get("title") or "", re.I)):
            continue
        snippet = item.get("snippet") or ""
        size = re.search(r"\b(\d[\d,]*\s*(?:-|\u2013|to)\s*\d[\d,]*|\d[\d,]*\+)\s+employees", snippet, re.I)
        return {"company_url": f"https://www.linkedin.com/company/{link.group(1)}", "employees": size.group(1) if size else None,
                "industry": _field("Industry", snippet), "headquarters": _field("Headquarters", snippet), "about": snippet[:300] or None}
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
    people: bool = True,
) -> dict[str, Any]:
    """
    1. Company page: the one the website links (``existing_linkedin``), else a search for the business's name
    2. People who run it, unless ``people`` is off
    """
    out: dict[str, Any] = {
        "linkedin_url": None,
        "linkedin_company_id": None,
        "decision_makers": [],
        "company": None,
        "source": None,
    }
    loc = city or ""
    linked = LINKEDIN_COMPANY_RE.search(existing_linkedin or "")
    if linked:
        slug = linked.group(1)
        found = _extract_company(await _search(f"site:linkedin.com/company/{slug}"), company_name, slug)
        url = f"https://www.linkedin.com/company/{slug}"
    else:
        q = f'site:linkedin.com/company "{company_name}"' + (f" {loc}" if loc else "")
        found = _extract_company(await _search(q, num=8), company_name)
        url = found["company_url"] if found else None
    if url:
        out.update(linkedin_url=url, linkedin_company_id=url.rsplit("/", 1)[-1], company=found,
                   source="site_html" if linked else "search_company")

    if people:
        people_q = f'"{company_name}" ({loc}) (owner OR founder OR "practice manager" OR director) site:linkedin.com/in'
        out["decision_makers"] = _extract_people(await _search(people_q, num=10), company_name)

    return out


async def enrich_lead_linkedin(lead: dict) -> dict:
    """Add the company page, what its search result says, and who runs the business. Safe to call always."""
    name = lead.get("name") or lead.get("company_name") or ""
    if not name or (os.getenv("LEADX_LINKEDIN_LOOKUP") or "1") == "0":
        return lead
    page, certain = site_company(lead)
    # Skip if we already have fresh decision makers and the website linked no page to read
    if not page and lead.get("decision_makers") and lead.get("linkedin_url"):
        return lead
    try:
        data = await lookup_linkedin_company(
            company_name=name,
            city=lead.get("city"),
            website=lead.get("website"),
            existing_linkedin=page,
            people=not lead.get("owner_name"),
        )
        raw = dict(lead.get("raw_extraction") or {})
        company = data.get("company")
        if data.get("linkedin_url") and (company or certain):
            social = lead.get("social_links") if isinstance(lead.get("social_links"), dict) else {}
            lead["linkedin_url"] = data["linkedin_url"]
            lead["linkedin_company_id"] = data.get("linkedin_company_id")
            lead["social_links"] = {**social, "linkedin": data["linkedin_url"]}
            raw["linkedin"] = company or {"company_url": data["linkedin_url"], "employees": None}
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
