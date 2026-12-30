"""State and national registers that add to a bulk order when map data runs short (free, no key).

Each row has the shape of ``open_data.country_places`` plus ``source``, ``source_url`` and, where the register names one,
``owner_name``. A register is only asked for the places and industries it covers.
"""
from __future__ import annotations

import asyncio
import csv
import logging
import os
import re
import time
from urllib.parse import urljoin
from typing import Any, Optional

import httpx

from app.integrations.prod import egress
from app.integrations.prod import world_registers
from app.integrations.prod.city_records import _CORPORATE, NAICS, _pick, _quote, _title, person

logger = logging.getLogger("lead_engine.public_registers")

MAX_ROWS = 50_000
# words in the requested industry -> part of the Washington contractor specialty ("" = every contractor)
WA_TRADES = {"contractor": "", "remodel": "", "plumb": "PLUMB", "hvac": "HVAC", "heating": "HVAC", "electric": "ELECTRIC", "roof": "ROOF",
             "landscap": "LANDSCAP", "paint": "PAINT", "floor": "FLOOR", "fenc": "FENC", "concrete": "CONCRETE", "mason": "MASONRY",
             "handyman": "HANDYMAN", "tree": "TREE", "drywall": "DRY WALL", "glaz": "GLAZ"}
CHILDCARE = {"daycare": 1, "day care": 1, "child care": 1, "childcare": 1, "preschool": 1, "nursery": 1}
# words in the requested industry -> Norwegian industry codes (NACE)
NORWAY = {"dent": "86.230", "plumb": "43.221", "electric": "43.210", "hair": "96.210", "salon": "96.210", "barber": "96.210",
          "restaurant": "56.110", "software": "62.100", "saas": "62.100", "account": "69.201", "law": "69.100", "attorney": "69.100",
          "real estate": "68.310", "realtor": "68.310", "architect": "71.110", "hotel": "55.100", "gym": "93.130", "fitness": "93.130"}


def _row(source: str, key: Any, page: str, name: Any, *, street: Any = None, city: Any = None, region: str = "", postcode: Any = None,
         phone: Any = None, email: Any = None, website: Any = None, owner: Optional[str] = None, category: Any = None) -> dict:
    return {"id": str(key), "source": source, "source_url": page, "name": _title(name), "street": _title(street) or None,
            "city": _title(city) or None, "region": region, "postcode": str(postcode or "")[:10] or None, "phone": phone,
            "email": email, "website": website, "socials": [], "owner_name": owner, "category": category, "confidence": None}


async def _socrata(c: httpx.AsyncClient, host: str, dataset: str, where: str, order: str, limit: int) -> list[dict]:
    r = await c.get(f"https://{host}/resource/{dataset}.json", params={"$where": where, "$order": order, "$limit": str(limit)})
    r.raise_for_status()
    return r.json()


async def _washington_contractors(c, industry, city, limit):
    trade = _pick(WA_TRADES, industry)
    if trade is None:
        return []
    where = "contractorlicensestatus='ACTIVE'"
    if trade:
        like = _quote("%" + trade + "%")  # plumbers and electricians are a licence type, the other trades a specialty
        where += f" and (upper(specialtycode1desc) like {like} or upper(contractorlicensetypecodedesc) like {like})"
    if city:
        where += f" and upper(city)={_quote(city.upper())}"
    rows = await _socrata(c, "data.wa.gov", "m8qx-ubtq", where, "contractorlicensenumber", limit)
    return [_row("wa_contractors", r.get("contractorlicensenumber"), "https://data.wa.gov/d/m8qx-ubtq", r.get("businessname"), street=r.get("address1"),
                 city=r.get("city"), region="WA", postcode=r.get("zip"), phone=r.get("phonenumber"),
                 owner=person(r.get("primaryprincipalname"), r.get("businessname") or ""), category=r.get("specialtycode1desc")) for r in rows]


async def _seattle(c, industry, city, limit):
    codes = _pick(NAICS, industry)
    if not codes or (city and city.lower() != "seattle"):
        return []
    where = "city='SEATTLE' and (" + " or ".join(f"naics_code like {_quote(x + '%')}" for x in codes) + ")"
    rows = await _socrata(c, "cos-data.seattle.gov", "wnbq-64tb", where, "city_account_number", limit)
    return [_row("seattle", r.get("city_account_number"), "https://data.seattle.gov/d/wnbq-64tb", r.get("trade_name") or r.get("business_legal_name"),
                 street=r.get("street_address"), city=r.get("city"), region="WA", postcode=r.get("zip"), phone=r.get("business_phone"),
                 category=r.get("naics_description")) for r in rows]


async def _pennsylvania_childcare(c, industry, city, limit):
    if not _pick(CHILDCARE, industry):
        return []
    where = f"upper(facility_city)={_quote(city.upper())}" if city else "facility_name is not null"
    rows = await _socrata(c, "data.pa.gov", "ajn5-kaxt", where, "mpi_id,mpi_location_id", limit)
    return [_row("pa_childcare", f"{r.get('mpi_id')}-{r.get('mpi_location_id')}", "https://data.pa.gov/d/ajn5-kaxt", r.get("facility_name"),
                 street=r.get("facility_address"), city=r.get("facility_city"), region="PA", postcode=r.get("facility_zip_code"),
                 phone=r.get("facility_phone"), email=r.get("facility_email"), category=r.get("provider_type")) for r in rows]


async def _new_york_childcare(c, industry, city, limit):
    if not _pick(CHILDCARE, industry):
        return []
    where = "facility_status in ('License','Registration')" + (f" and upper(city)={_quote(city.upper())}" if city else "")
    rows = await _socrata(c, "data.ny.gov", "cb42-qumz", where, "facility_id", limit)
    out = []
    for r in rows:
        name, provider = r.get("facility_name") or "", str(r.get("provider_name") or "")
        # "Carol L. Bishop-Bender" is a person; "Kids Club Inc" is not, and person() drops it.
        owner = person(", ".join(reversed(provider.rsplit(" ", 1))), name) if " " in provider else None
        out.append(_row("ny_childcare", r.get("facility_id"), "https://data.ny.gov/d/cb42-qumz", name, street=r.get("street_name"), city=r.get("city"),
                        region="NY", postcode=r.get("zip_code"), phone=r.get("phone_number"), owner=owner, category=r.get("program_type")))
    return out


async def _norway(c, industry, city, limit):
    code = _pick(NORWAY, industry)
    if not code:
        return []
    out: list[dict] = []
    # shortcut: the search returns at most 10,000 rows per query, split by municipality if a customer needs more.
    for page in range(min(10, -(-limit // 1000))):
        r = await c.get("https://data.brreg.no/enhetsregisteret/api/enheter", params={"naeringskode": code, "size": "1000", "page": str(page), "konkurs": "false"})
        r.raise_for_status()
        units = (r.json().get("_embedded") or {}).get("enheter") or []
        for u in units:
            at = u.get("forretningsadresse") or u.get("postadresse") or {}
            if city and city.upper() not in {str(at.get("poststed") or "").upper(), str(at.get("kommune") or "").upper()}:
                continue
            number = u.get("organisasjonsnummer")
            out.append(_row("brreg", number, f"https://virksomhet.brreg.no/nb/oppslag/enheter/{number}", u.get("navn"),
                            street=", ".join(at.get("adresse") or []), city=at.get("poststed"), postcode=at.get("postnummer"),
                            phone=u.get("mobil") or u.get("telefon"), email=u.get("epostadresse"), website=u.get("hjemmeside"), category=code))
        if len(units) < 1000:
            break
    return out


# What each free source can fill in. The score is 25 for each of phone, email, owner and website it gives.
CATALOG = [{"name": n, "covers": c, "trades": t, "gives": g.split(), "score": 25 * len(g.split())} for n, c, t, g in (
    ("Overture Maps", "Worldwide", "All", "phone email website"),
    ("Washington contractors", "US: Washington", "Contractors", "phone owner"),
    ("Seattle licences", "US: Seattle", "Most trades", "phone"),
    ("Pennsylvania childcare", "US: Pennsylvania", "Childcare", "phone email"),
    ("New York childcare", "US: New York", "Childcare", "phone owner"),
    ("US motor carrier census", "US: all states", "Trucking, movers", "phone email owner"),
    ("Care Quality Commission directory", "England", "Dentists, care homes, doctors, home care", "phone website"),
    ("Norway business register", "Norway", "Dentists, trades, salons", "phone email website"),
    ("Mexico DENUE", "Mexico", "Most trades", "phone email website"),
    ("BC city licences", "Canada: Burnaby, Victoria, Maple Ridge, Coquitlam, Delta", "Most trades", "phone email"),
    ("Calgary licences", "Canada: Calgary", "Salons and some trades", ""),
)]


_OFFICER_TITLE = re.compile(r"[\s,/-]+(owner|president|vice president|ceo|manager|member|secretary|partner)$", re.I)


def _officer(value: Any) -> dict:
    """The census field holds a person, written first name first, sometimes with the title after it."""
    text = re.sub(r"\s+", " ", str(value or "")).strip(" .,")
    title = _OFFICER_TITLE.search(text)
    text = text[:title.start()] if title else text
    if not 2 <= len(text.split()) <= 4 or _CORPORATE.search(text):
        return {"owner_name": None, "owner_title": None}
    return {"owner_name": _title(text), "owner_title": title.group(1).title() if title else "Company officer"}


def _trucking(region: str):
    """US federal motor carrier census: every active trucking and moving company, with its first named officer."""
    async def motor_carriers(c, industry, city, limit):
        words = industry.strip().lower()
        moving = words.startswith(("mov", "household"))
        if not moving and not words.startswith(("truck", "freight", "carrier", "haul")):
            return []
        where = "status_code='A' and phone is not null" + (f" and phy_state={_quote(region)}" if region else "")
        if city:
            where += f" and upper(phy_city)={_quote(city.upper())}"
        if moving:
            where += " and crgo_household='X'"
        rows = await _socrata(c, "data.transportation.gov", "az4n-8mr2", where, "dot_number DESC", limit)
        return [{**_row("fmcsa", r.get("dot_number"), "https://data.transportation.gov/d/az4n-8mr2", r.get("dba_name") or r.get("legal_name"),
                     city=r.get("phy_city"),  # no street: many carriers are one person working from home
                     region=r.get("phy_state") or region, postcode=r.get("phy_zip"),
                     phone=r.get("phone"), email=r.get("email_address"), category="motor carrier"),
                 **_officer(r.get("company_officer_1"))} for r in rows]
    return motor_carriers


_CQC_PAGE = "https://www.cqc.org.uk/about-us/transparency/using-cqc-data"
CQC_SERVICES = {"dent": "dentist", "care home": "homes", "nursing": "nursing homes", "home care": "homecare", "doctor": "doctors", "gp ": "doctors"}
_cqc: tuple[float, list[dict]] = (0.0, [])


async def _cqc_directory(c: httpx.AsyncClient) -> list[dict]:
    """England's care regulator publishes every registered location as one file (Open Government Licence). Read once a day."""
    global _cqc
    if _cqc[1] and time.monotonic() - _cqc[0] < 86_400:
        return _cqc[1]
    named = {"User-Agent": "Acelune-Discovery/4.0"}  # the site refuses a client that does not say who it is
    page = await c.get(_CQC_PAGE, headers=named, follow_redirects=True)
    page.raise_for_status()
    link = re.search(r'href="([^"]*CQC_directory\.csv)"', page.text)
    if not link:
        raise ValueError("care directory link not found")
    got = await c.get(urljoin(_CQC_PAGE, link.group(1)), headers=named, follow_redirects=True)
    got.raise_for_status()
    lines = got.text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Name,"))
    _cqc = (time.monotonic(), list(csv.DictReader(lines[start:])))
    return _cqc[1]


async def _care_quality(c, industry, city, limit):
    service = _pick(CQC_SERVICES, f"{industry} ")
    if service is None:
        return []
    town, out = city.lower(), []
    for r in await _cqc_directory(c):
        if service not in str(r.get("Service types") or "").lower():
            continue
        street, _, last = str(r.get("Address") or "").rpartition(",")
        if town and town not in {last.strip().lower(), str(r.get("Local authority") or "").lower(), str(r.get("Region") or "").lower()}:
            continue
        out.append(_row("cqc", r.get("CQC Location ID (for office use only)"), r.get("Location URL") or _CQC_PAGE, r.get("Name"), street=street,
                        city=last.strip(), postcode=r.get("Postcode"), phone=r.get("Phone number"),
                        website=r.get("Service's website (if available)"), category=r.get("Service types")))
        if len(out) >= limit:
            break
    return out


def _sources(country: str, region: Optional[str]) -> list:
    if country == "NO":
        return [_norway] if not region else []
    if country == "GB":
        return world_registers.sources(country, region) + [_care_quality]
    if country != "US":
        return world_registers.sources(country, region)
    by_state = {"WA": [_washington_contractors, _seattle], "PA": [_pennsylvania_childcare], "NY": [_new_york_childcare]}
    local = by_state.get(region.upper(), []) if region else [f for fs in by_state.values() for f in fs]
    return local + [_trucking((region or "").upper())]


async def register_places(industry: str, country: str, region: Optional[str] = None, city: Optional[str] = None, *, limit: int = MAX_ROWS) -> list[dict]:
    """Rows from every register that covers the search. One that fails is logged and left out."""
    sources = _sources(country, region)
    if not sources:
        return []
    token = os.getenv("SOCRATA_APP_TOKEN", "").strip()
    async with egress.client(timeout=60, headers={"X-App-Token": token} if token else {}) as client:
        results = await asyncio.gather(*(f(client, industry, (city or "").strip(), limit) for f in sources), return_exceptions=True)
    for f, got in zip(sources, results):
        if isinstance(got, BaseException):
            logger.warning("register %s failed: %s", f.__name__.lstrip("_"), type(got).__name__)
    return _unique([row for got in results if isinstance(got, list) for row in got if row["name"] and not re.match(r"^\W*$", row["name"])])[:limit]


def _unique(rows: list[dict]) -> list[dict]:
    """One row per business: same name, street and phone. Without a house number or phone there is too little to tell two apart."""
    seen: dict[Any, dict] = {}
    for row in rows:
        name, street, phone = (re.sub(r"\W", "", str(row.get(k) or "").lower()) for k in ("name", "street", "phone"))
        key = (name, street, phone) if phone or re.search(r"\d", street) else (row["source"], row["id"])
        seen.setdefault(key, row)
    return list(seen.values())
