"""Public licence and registration records from US cities and states (open data, no key).

They add what map data lacks: the owner's name, a licensed phone number and the date the business opened. A record without a
phone is mostly evidence for a business another source also found (see free_discovery.keep_row).

Env: SOCRATA_APP_TOKEN (optional, higher rate limit), LEADX_CITY_RECORDS_MAX (100000 rows per dataset).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import string
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from app.integrations.prod import egress
from app.integrations.prod.industry_terms import canonical

logger = logging.getLogger("lead_engine.city_records")

_US_LOC = re.compile(r"^\s*([A-Za-z.' -]+?)\s*,\s*([A-Za-z]{2})\b")
_CORPORATE = re.compile(r"\b(llc|l\.l\.c|inc|corp|corporation|co|company|ltd|lp|llp|pllc|pc|pa|group|holdings|enterprises|services|salon|spa|studio|shop|trust|partners)\b|[\d&@/]", re.I)

# words in the requested industry -> NAICS code prefixes
NAICS = {"dent": ("621210",), "chiro": ("621310",), "salon": ("81211",), "barber": ("812111",), "nail": ("812113",), "spa": ("812112", "812199"),
         "gym": ("713940",), "fitness": ("713940",), "yoga": ("713940",), "plumb": ("238220",), "hvac": ("238220",), "heating": ("238220",),
         "electric": ("238210",), "roof": ("238160",), "law": ("5411",), "attorney": ("5411",), "restaurant": ("7225",), "cafe": ("722515",), "coffee": ("722515",),
         "software": ("5415", "5132"), "saas": ("5415", "5132"), "account": ("5412",), "real estate": ("531210",), "realtor": ("531210",), "vet": ("541940",),
         "auto repair": ("8111",), "mechanic": ("8111",), "clean": ("561720",), "janitor": ("561720",), "landscap": ("561730",), "insurance": ("524210",),
         "contractor": ("236",), "remodel": ("236",), "photograph": ("54192",), "marketing": ("5418",), "architect": ("541310",), "hotel": ("7211",)}
TEXAS = {"salon": ("Full Service Establishment", "Manicurist/Esthetician Establishment"), "nail": ("Manicurist Establishment", "Manicurist/Esthetician Establishment"),
         "barber": ("Full Service Establishment",), "spa": ("Esthetician Establishment", "Full Service Establishment"), "electric": ("Electrical Contractor",)}
CHICAGO = {"salon": "Hair Services", "barber": "Hair Services", "nail": "Nail Services", "spa": "Massage", "restaurant": "Dining", "cafe": "Food Prepared Onsite", "coffee": "Food Prepared Onsite",
           "auto repair": "Motor Vehicle Repair", "mechanic": "Motor Vehicle Repair", "contractor": "Home Repair", "remodel": "Home Repair", "daycare": "Children", "child care": "Children",
           "gym": "Physical Fitness", "fitness": "Physical Fitness"}
NEW_YORK_CITY = {"contractor": "Home Improvement Contractor", "remodel": "Home Improvement Contractor", "hotel": "Hotel", "car wash": "Car Wash", "parking": "Garage & Parking Lot",
                 "tow": "Tow Truck Company", "staffing": "Employment Agency", "storage": "Self-Storage Facility", "laundry": "Industrial Laundry"}
_ALL_BOROUGHS = ("Manhattan", "Brooklyn", "Queens", "Bronx", "Staten Island")
_BOROUGHS = {"new york": _ALL_BOROUGHS, "new york city": _ALL_BOROUGHS, **{b.lower(): (b,) for b in _ALL_BOROUGHS}}


def _pick(table: dict, industry: str) -> Any:
    words = (industry or "").lower()
    words = {"dental": "dentist", "medspa": "med spa"}.get(words, words)
    return next((v for k, v in table.items() if re.search(rf"\b{re.escape(k)}", words)), None)


def person(value: Any, business: str = "", last_first: bool = False) -> Optional[str]:
    """'KRIEG, JASON D' -> 'Jason D Krieg'. None when it is a company or repeats the business name."""
    text = re.sub(r"\s+", " ", str(value or "")).strip(" .,")
    if not text or _CORPORATE.search(text) or text.lower() == business.strip().lower():
        return None
    if "," in text:
        last, first = (p.strip() for p in text.split(",", 1))
        text = f"{first} {last}"
    elif last_first:
        last, _, first = text.partition(" ")
        text = f"{first} {last}".strip()
    else:
        return None  # no reliable sign that this is a person
    return _title(text) if 2 <= len(text.split()) <= 4 else None


def _date(value: Any) -> Optional[str]:
    for fmt, size in (("%Y-%m-%d", 10), ("%m/%d/%Y", 10)):
        try:
            when = datetime.strptime(str(value or "")[:size], fmt).replace(tzinfo=timezone.utc)
            return when.isoformat() if when <= datetime.now(timezone.utc) else None
        except ValueError:
            continue
    return None


def _title(value: Any) -> str:
    text = string.capwords(re.sub(r"\s+", " ", str(value or "")).strip())
    return re.sub(r"\b(llc|pllc|llp|lp|pc|dds|dmd|md|ii|iii)\b", lambda m: m.group(0).upper(), text, flags=re.I)


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _row(dataset: str, key: Any, name: Any, address: str, **extra: Any) -> dict:
    return {"name": _title(name), "address": address, "id": f"{dataset}:{key}", "website": None, "email": None, "phone": None, **extra}


async def _get(client: httpx.AsyncClient, host: str, dataset: str, **query: str) -> list[dict]:
    """Every matching row up to ``limit``, a page at a time."""
    total = int(query.pop("limit", 0) or 1000)
    if "group" not in query:
        query.setdefault("order", ":id")  # pages only line up in a fixed order
    rows: list[dict] = []
    while len(rows) < total:
        size = min(2000, total - len(rows))
        r = await client.get(f"https://{host}/resource/{dataset}.json",
                             params={f"${k}": v for k, v in {**query, "limit": str(size), "offset": str(len(rows))}.items()})
        r.raise_for_status()
        page = r.json()
        rows += page
        if len(page) < size:
            break
    return rows


async def _texas(c, industry, city, limit):
    kinds = _pick(TEXAS, industry)
    if not kinds:
        return []
    rows = await _get(c, "data.texas.gov", "7358-krk7", where=f"license_type in ({','.join(map(_quote, kinds))}) and business_city_state_zip like {_quote(city.upper() + ' %')}", limit=limit)
    out = []
    for r in rows:
        name = r.get("business_name") or ""
        zipc = re.search(r"\b\d{5}\b", str(r.get("business_city_state_zip") or ""))
        out.append(_row("tdlr", r.get("license_number"), name, f"{str(r.get('business_address_line1') or '').title()}, {city}, TX {zipc.group(0) if zipc else ''}".strip(),
                        phone=r.get("business_telephone"), owner_name=person(r.get("owner_name"), name)))
    return out


async def _new_york_state(c, industry, city, limit):
    if not re.search(r"\b(salon|barber|nail|spa|medspa|beauty)", industry.lower()):
        return []
    kinds = "'DOSBARSHOPOWNER'" if "barber" in industry.lower() else "'DOSAEBUSINESS','DOSBARSHOPOWNER'"
    rows = await _get(c, "data.ny.gov", "y3u4-jbgh", where=f"upper(business_city)={_quote(city.upper())} and license_type in ({kinds})", limit=limit)
    return [_row("nydos", r.get("license_number"), r.get("business_name"), f"{str(r.get('business_address_1') or '').title()}, {city}, NY {r.get('business_zip') or ''}",
                 owner_name=person(r.get("license_holder_name"), r.get("business_name") or "", last_first=True), opened_at=_date(r.get("license_issue_date"))) for r in rows]


async def _new_york_city(c, industry, city, limit):
    kind, boroughs = _pick(NEW_YORK_CITY, industry), _BOROUGHS.get(city.lower())
    if not kind or not boroughs:
        return []
    wanted = ", ".join(_quote(b) for b in boroughs)
    rows = await _get(c, "data.cityofnewyork.us", "w7w3-xahh", where=f"license_status='Active' and business_category={_quote(kind)} and address_borough in ({wanted})", limit=limit)
    return [_row("nycdcwp", r.get("license_nbr"), r.get("dba_trade_name") or r.get("business_name"),
                 f"{r.get('address_building') or ''} {str(r.get('address_street_name') or '').title()}, {r.get('address_borough') or city}, NY {r.get('address_zip') or ''}",
                 legal_name=r.get("business_name"), phone=r.get("contact_phone"), opened_at=_date(r.get("license_creation_date"))) for r in rows]


# Mail companies: an address there says nothing about the business's own website.
_MAILBOXES = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com", "icloud.com", "live.com", "msn.com", "me.com", "optonline.net", "optimum.net",
              "optline.net", "verizon.net", "att.net", "earthlink.net", "rcn.com", "comcast.net", "nyc.rr.com", "protonmail.com", "ymail.com"}


def _filed(value: Any) -> dict:
    """The address a licence holder filed is theirs, whatever it is called. One on a domain of its own also names the website."""
    email = str(value or "").strip().lower()
    if email.count("@") != 1:
        return {}
    domain = email.rsplit("@", 1)[1]
    own = "." in domain and re.fullmatch(r"[a-z0-9.-]+", domain) and domain not in _MAILBOXES
    return {"email": email, "email_filed": email, **({"website": f"https://{domain}"} if own else {})}


_ZIP_BOROUGH = {"100": "Manhattan", "101": "Manhattan", "102": "Manhattan", "103": "Staten Island", "104": "Bronx", "112": "Brooklyn",
                "111": "Queens", "113": "Queens", "114": "Queens", "116": "Queens"}


# trade -> (the Department of Buildings licence types, what the holder is called)
_NYC_LICENCES = {"plumber": (("MASTER PLUMBER",), "Licensed master plumber"),
                 "electrician": (("ELECTRICAL FIRM", "ELECTRICAL CONTRACTOR"), "Licensed electrician"),
                 "contractor": (("GENERAL CONTRACTOR",), "Licensed general contractor")}


async def _new_york_city_plumbers(c, industry, city, limit):
    """Licensed plumbers, electricians and general contractors, from the Department of Buildings: name, address, phone and email."""
    boroughs = _BOROUGHS.get(city.lower())
    words = canonical(industry)
    trade = "plumber" if "plumb" in words else "electrician" if "electric" in words else "contractor" if words in ("contractor", "general contractor") else None
    if not trade or not boroughs:
        return []
    kinds, title = _NYC_LICENCES[trade]
    rows = await _get(c, "data.cityofnewyork.us", "t8hj-ruu2", where=f"license_type in ({','.join(map(_quote, kinds))}) and license_status='ACTIVE'", limit=limit)
    out: dict[str, dict] = {}
    for r in rows:
        name = str(r.get("business_name") or "").strip()
        if not name or name.lower() in out:  # one business can hold several licences
            continue
        # The building number's first digit is the borough, else the postcode says it. Neither: the business is outside the city.
        borough = ({"1": "Manhattan", "2": "Bronx", "3": "Brooklyn", "4": "Queens", "5": "Staten Island"}.get(str(r.get("bin") or "")[:1])
                   or _ZIP_BOROUGH.get(str(r.get("business_zip_code") or "")[:3]))
        if borough and borough not in boroughs:
            continue
        town = borough or str(r.get("license_business_city") or "").strip().title()
        address = f"{r.get('business_house_number') or ''} {str(r.get('business_street_name') or '').title()}, {town}, {r.get('business_state') or 'NY'} {r.get('business_zip_code') or ''}"
        holder = f"{r.get('first_name') or ''} {r.get('last_name') or ''}".strip()
        out[name.lower()] = _row("nycdob", r.get("license_number"), name, address, city=town or None,
                                 phone=r.get("business_phone_number"), **_filed(r.get("business_email")),
                                 **({"owner_name": _title(holder), "owner_title": title} if holder else {}))
    return list(out.values())


async def _chicago(c, industry, city, limit):
    activity = _pick(CHICAGO, industry)
    if not activity:
        return []
    fields = "account_number,site_number,doing_business_as_name,legal_name,address,zip_code"
    rows = await _get(c, "data.cityofchicago.org", "r5kz-chrr", select=f"{fields},min(license_start_date) as first", where=f"business_activity like {_quote('%' + activity + '%')} and city='CHICAGO'",
                      group=fields, having=f"max(expiration_date)>{_quote(datetime.now(timezone.utc).strftime('%Y-%m-%d'))}", order="first desc", limit=limit)
    accounts = list(dict.fromkeys(str(r["account_number"]) for r in rows if r.get("account_number")))
    pages = await asyncio.gather(*(_get(c, "data.cityofchicago.org", "ezma-pppn", where=f"account_number in ({','.join(map(_quote, accounts[i:i + 300]))})", limit="5000")
                                   for i in range(0, len(accounts), 300)), return_exceptions=True)
    owners: dict[str, tuple[int, str, str]] = {}
    for o in (o for page in pages if isinstance(page, list) for o in page):
        first, last, title = o.get("owner_first_name"), o.get("owner_last_name"), str(o.get("owner_title") or "").title()
        rank = 0 if re.search(r"owner|proprietor", title, re.I) else 1 if re.search(r"president|ceo|member|manag", title, re.I) else 2
        key = str(o.get("account_number"))
        if first and last and (key not in owners or rank < owners[key][0]):
            owners[key] = (rank, _title(f"{first} {last}"), title)
    out = []
    for r in rows:
        _, owner, title = owners.get(str(r.get("account_number")), (0, None, None))
        out.append(_row("chicago", f"{r.get('account_number')}-{r.get('site_number')}", r.get("doing_business_as_name") or r.get("legal_name"), f"{str(r.get('address') or '').title()}, {city}, IL {r.get('zip_code') or ''}",
                        legal_name=r.get("legal_name"), owner_name=owner, owner_title=title, opened_at=_date(r.get("first"))))
    return out


async def _san_francisco(c, industry, city, limit):
    codes = _pick(NAICS, industry)
    if not codes:
        return []
    where = " or ".join(f"self_reported_naics_code like {_quote(x + '%')}" for x in codes)
    rows = await _get(c, "data.sf.gov", "g8m3-pdis", where=f"location_end_date is null and dba_end_date is null and city='San Francisco' and ({where})", order="location_start_date desc", limit=limit)
    return [_row("sf", r.get("uniqueid"), r.get("dba_name"), f"{r.get('full_business_address') or ''}, {city}, CA {r.get('business_zip') or ''}",
                 legal_name=r.get("ownership_name"), opened_at=_date(r.get("location_start_date"))) for r in rows]


async def _los_angeles(c, industry, city, limit):
    codes = _pick(NAICS, industry)
    if not codes:
        return []
    where = " or ".join(f"naics like {_quote(x + '%')}" for x in codes)
    rows = await _get(c, "data.lacity.org", "6rrh-rzua", where=f"city='LOS ANGELES' and ({where})", order="location_start_date desc", limit=limit)
    return [_row("la", r.get("location_account"), r.get("dba_name") or r.get("business_name"), f"{str(r.get('street_address') or '').title()}, {city}, CA {str(r.get('zip_code') or '')[:5]}",
                 legal_name=r.get("business_name"), opened_at=_date(r.get("location_start_date"))) for r in rows]


def _datasets(city: str, state: str) -> list:
    city = city.lower()
    return [fn for fn, ok in ((_texas, state == "TX"), (_new_york_state, state == "NY"), (_new_york_city, state == "NY" and city in _BOROUGHS),
                              (_new_york_city_plumbers, state == "NY" and city in _BOROUGHS), (_chicago, (city, state) == ("chicago", "IL")),
                              (_san_francisco, (city, state) == ("san francisco", "CA")), (_los_angeles, (city, state) == ("los angeles", "CA"))) if ok]


async def city_records(industry: str, location: str) -> list[dict]:
    m = _US_LOC.match(location or "")
    datasets = _datasets(m.group(1).strip(), m.group(2).upper()) if m else []
    if not datasets:
        return []
    city, limit = m.group(1).strip().title(), os.getenv("LEADX_CITY_RECORDS_MAX", "100000")
    token = os.getenv("SOCRATA_APP_TOKEN", "").strip()
    async with egress.client(timeout=30, headers={"X-App-Token": token} if token else {}) as client:
        results = await asyncio.gather(*(fn(client, industry or "", city, limit) for fn in datasets), return_exceptions=True)
    failed = [r for r in results if isinstance(r, BaseException)]
    for exc in failed:
        logger.warning("city records failed: %s", type(exc).__name__)
    if failed and len(failed) == len(results):
        raise failed[0]  # shown as a failed source instead of "0 rows"
    return [row for r in results if isinstance(r, list) for row in r if row["name"]]
