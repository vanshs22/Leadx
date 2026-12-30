"""People Data Labs, FullEnrich and Google Places: a key alone switches each on.

Request and answer shapes follow each vendor's documentation; none has been run against a paid account yet.
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from app.integrations.prod import data_keys, egress
from app.integrations.prod.utils import extract_domain

FULLENRICH_WAIT_SECONDS = 100


def _person(lead: dict) -> tuple[str, str] | None:
    parts = str(lead.get("owner_name") or "").split()
    return (parts[0], parts[-1]) if len(parts) > 1 else None


def _kept(found: dict, fields: list[str], error: str | None) -> dict:
    """Only what was asked for and is text or a number. An error is reported when it left nothing."""
    out = {k: v for k, v in found.items() if k in fields and isinstance(v, (str, int)) and not isinstance(v, bool) and v != ""}
    return out if out or not error else {"_error": error}


async def peopledatalabs(lead: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    key = data_keys.key("PDL_API_KEY")
    if not key:
        return {}
    domain = extract_domain(str(lead.get("website") or ""))
    wanted, found, error = set(fields), {}, None
    async with egress.client(timeout=20, headers={"X-Api-Key": key}) as client:
        if wanted & {"employee_count", "industry", "founded_year", "linkedin_url", "description"} and (domain or lead.get("name")):
            params = {"website": domain} if domain else {"name": lead.get("name"), "location": lead.get("city") or ""}
            r = await client.get("https://api.peopledatalabs.com/v5/company/enrich", params=params)
            if r.status_code == 200:  # billed per match; no match answers 404
                await asyncio.to_thread(data_keys.used, "peopledatalabs")
                company = r.json() or {}
                link = str(company.get("linkedin_url") or "")
                found |= {"employee_count": company.get("employee_count"), "industry": company.get("industry"), "founded_year": company.get("founded"),
                          "description": company.get("summary"), "linkedin_url": f"https://{link}" if link and "://" not in link else link}
            elif r.status_code != 404:
                error = f"http_{r.status_code}"
        person = _person(lead)
        if person and domain and wanted & {"email", "phone"}:
            r = await client.get("https://api.peopledatalabs.com/v5/person/enrich",
                                 params={"first_name": person[0], "last_name": person[1], "company": domain, "min_likelihood": "6"})
            if r.status_code == 200:
                await asyncio.to_thread(data_keys.used, "peopledatalabs")
                data = (r.json() or {}).get("data") or {}
                found |= {"email": data.get("work_email"), "phone": data.get("mobile_phone")}
            elif r.status_code != 404:
                error = f"http_{r.status_code}"
    return _kept(found, fields, error)


async def fullenrich(lead: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    """Looks up one named person. A phone costs about ten times an email, so it is only asked for when wanted."""
    key = data_keys.key("FULLENRICH_API_KEY")
    person, domain = _person(lead), extract_domain(str(lead.get("website") or ""))
    wanted = [field for name, field in (("email", "contact.work_emails"), ("phone", "contact.phones")) if name in fields]
    if not (key and person and domain and wanted):
        return {}
    base = "https://app.fullenrich.com/api/v2/contact/enrich/bulk"
    async with egress.client(timeout=20, headers={"Authorization": f"Bearer {key}"}) as client:
        r = await client.post(base, json={"name": "lead", "data": [{"first_name": person[0], "last_name": person[1], "domain": domain,
                                                                    "enrich_fields": wanted}]})
        if r.status_code >= 400:
            return {"_error": f"http_{r.status_code}"}
        job, until = (r.json() or {}).get("enrichment_id"), time.monotonic() + FULLENRICH_WAIT_SECONDS
        while job and time.monotonic() < until:
            await asyncio.sleep(10)
            r = await client.get(f"{base}/{job}")
            if r.status_code == 400 and "in_progress" in r.text:
                continue
            if r.status_code >= 400:
                return {"_error": f"http_{r.status_code}"}
            got = r.json() or {}
            if got.get("status") in ("CREATED", "IN_PROGRESS"):
                continue
            if got.get("status") != "FINISHED":
                return {"_error": str(got.get("status") or "unknown").lower()}
            await asyncio.to_thread(data_keys.used, "fullenrich")
            info = ((got.get("data") or [{}])[0] or {}).get("contact_info") or {}
            return _kept({"email": (info.get("most_probable_work_email") or {}).get("email"),
                          "phone": (info.get("most_probable_phone") or {}).get("number")}, fields, None)
    return {"_error": "not_finished_in_time"}


def _same_name(a: str, b: str) -> bool:
    a, b = (re.sub(r"[^a-z0-9]|\b(llc|inc|ltd|co)\b", "", str(x or "").lower()) for x in (a, b))
    return bool(a and b) and (a in b or b in a)


async def google_places(lead: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    key = data_keys.key("GOOGLE_PLACES_API_KEY")
    name = str(lead.get("name") or "").strip()
    where = str(lead.get("address") or lead.get("city") or "").strip()
    if not (key and name and where and set(fields) & {"website", "phone", "address"}):
        return {}
    async with egress.client(timeout=20) as client:
        r = await client.post("https://places.googleapis.com/v1/places:searchText", json={"textQuery": f"{name} {where}", "pageSize": 3},
                              headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask":
                                       "places.displayName,places.websiteUri,places.nationalPhoneNumber,places.formattedAddress"})
    if r.status_code >= 400:
        return {"_error": f"http_{r.status_code}"}
    await asyncio.to_thread(data_keys.used, "google_places")
    for place in (r.json() or {}).get("places") or []:
        if _same_name((place.get("displayName") or {}).get("text"), name):
            return _kept({"website": place.get("websiteUri"), "phone": place.get("nationalPhoneNumber"), "address": place.get("formattedAddress")},
                         fields, None)
    return {}


ADAPTERS = {"peopledatalabs": peopledatalabs, "fullenrich": fullenrich, "google_places": google_places}
