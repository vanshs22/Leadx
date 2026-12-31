"""State and national registers that add to a bulk order when map data runs short (free, no key).

Each row has the shape of ``open_data.country_places`` plus ``source``, ``source_url`` and, where the register names one,
``owner_name``. A register is only asked for the places and industries it covers.
"""
from __future__ import annotations

import asyncio
import csv
import functools
import heapq
import html
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import urljoin
from typing import Any, Optional

import httpx

from app.integrations.prod import egress
from app.integrations.prod import world_registers
from app.integrations.prod.city_records import _CORPORATE, NAICS, _date, _get, _pick, _quote, _title, person

logger = logging.getLogger("lead_engine.public_registers")

MAX_ROWS = 50_000
# words in the requested industry -> part of the Washington contractor specialty ("" = every contractor)
WA_TRADES = {"plumb": "PLUMB", "hvac": "HVAC", "heating": "HVAC", "electric": "ELECTRIC", "roof": "ROOF",
             "landscap": "LANDSCAP", "paint": "PAINT", "floor": "FLOOR", "fenc": "FENC", "concrete": "CONCRETE", "mason": "MASONRY",
             "handyman": "HANDYMAN", "tree": "TREE", "drywall": "DRY WALL", "glaz": "GLAZ", "remodel": "", "contractor": ""}
CHILDCARE = {"daycare": 1, "day care": 1, "child care": 1, "childcare": 1, "preschool": 1, "nursery": 1}
# words in the requested industry -> Norwegian industry codes (NACE)
NORWAY = {"dent": "86.230", "plumb": "43.221", "electric": "43.210", "hair": "96.210", "salon": "96.210", "barber": "96.210",
          "restaurant": "56.110", "software": "62.100", "saas": "62.100", "account": "69.201", "law": "69.100", "attorney": "69.100",
          "real estate": "68.310", "realtor": "68.310", "architect": "71.110", "hotel": "55.100", "gym": "93.130", "fitness": "93.130"}


def _row(source: str, key: Any, page: str, name: Any, *, street: Any = None, city: Any = None, region: str = "", postcode: Any = None,
         phone: Any = None, email: Any = None, website: Any = None, owner: Optional[str] = None, category: Any = None,
         opened_at: Optional[str] = None) -> dict:
    return {"id": str(key), "source": source, "source_url": page, "name": _title(name), "street": _title(street) or None,
            "city": _title(city) or None, "region": region, "postcode": str(postcode or "")[:10] or None, "phone": phone,
            "email": email, "website": website, "socials": [], "owner_name": owner, "category": category, "confidence": None,
            **({"opened_at": opened_at} if opened_at else {})}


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


# words in the requested industry -> words the registers write in their type or name columns
TYPE_WORDS = {"plumb": ["PLUMB"], "hvac": ["HEAT", "AIR COND", "HVAC", "MECHANICAL"],
              "heating": ["HEAT", "HVAC", "MECHANICAL"], "electric": ["ELECTRIC"], "roof": ["ROOF"], "paint": ["PAINT"], "landscap": ["LANDSCAP"],
              "concrete": ["CONCRETE"], "floor": ["FLOOR"], "fenc": ["FENC"], "mason": ["MASON"], "handyman": ["HANDYMAN"], "locksmith": ["LOCKSMITH"],
              "home inspect": ["INSPECT"], "remodel": ["CONTRACTOR", "REMODEL"], "contractor": ["CONTRACTOR"], "dent": ["DENT"], "law firm": ["ATTORNEY", "LAWYER"], "lawyer": ["ATTORNEY", "LAWYER"], "attorney": ["ATTORNEY", "LAWYER"], "restaurant": ["RESTAURANT"],
              "salon": ["BEAUTY", "SALON"], "barber": ["BARBER"], "nail": ["NAIL"], "massage": ["MASSAGE"], "spa": ["MASSAGE", " SPA"], "real estate": ["REAL ESTATE"],
              "realtor": ["REAL ESTATE"], "account": ["CPA", "ACCOUNT"], "clean": ["JANITOR", "CLEAN"], "janitor": ["JANITOR"], "vet": ["VETERINAR"],
              "chiro": ["CHIROPRAC"], "gym": ["FITNESS"], "fitness": ["FITNESS"], "auto repair": ["AUTO REPAIR", "AUTOMOTIVE"], "mechanic": ["AUTO REPAIR", "AUTOMOTIVE"],
              "insurance": ["INSURANCE"], "architect": ["ARCHITECT"], "engineer": ["ENGINEER"], "hotel": ["HOTEL"]}
_BUILDING = ("contractor", "remodel", "plumb", "hvac", "heating", "electric", "roof", "paint", "landscap", "concrete", "floor", "fenc", "mason", "handyman")

# Open registers read by one reader: a new city is one entry. ``look``: columns the trade is searched in. ``trades``: a register
# of builders is only asked for building trades. ``group``: the register repeats a business, one row per permit.
OPEN = {
    "or_contractors": dict(host="data.oregon.gov", dataset="g77e-6bhs", region="OR", key="license_number", name="full_name", street="address", town="city",
                           postcode="zip_code", phone="phone_number", owner="rmi_name", where="state='OR'", look=("endorsement_text", "full_name"),
                           trades=_BUILDING + ("locksmith", "home inspect")),
    "orlando": dict(host="data.cityoforlando.net", dataset="7388-4re5", region="FL", only="orlando", key="case_number", name="business_name",
                    street="business_address", phone="phone", owner="business_owner_name", opened="business_open_date", where="license_status='Open'",
                    look=("license_type",)),
    "new_orleans": dict(host="data.nola.gov", dataset="iqay-p646", region="LA", only="new orleans", key="businesslicensenumber", name="businessname",
                        street="businessaddress", town="city", postcode="zip", phone="businessphone", owner="ownername", opened="businessstartdate",
                        look=("businesstype", "businessname")),
    "ny_public_works": dict(host="data.ny.gov", dataset="i4jv-zkey", region="NY", key="certificate_number", name="dba_name", legal="business_name",
                            street="address", town="city", postcode="zip_code", phone="phone", where="status='Active' and state='NY'",
                            look=("business_name", "dba_name"), trades=_BUILDING),
    "san_diego_permits": dict(host="internal-sandiegocounty.data.socrata.com", dataset="4ju2-mf55", region="CA", group="contractor_license_number",
                              key="contractor_license_number", name="constractor_company_name", street="contractor_address_1", town="contractor_city",
                              postcode="contractor_zip_code", phone="contractor_phone", email="contractor_email", owner="contractor_full_name", where="contractor_phone is not null",
                              look=("constractor_company_name",), trades=_BUILDING),
    "austin_permits": dict(host="datahub.austintexas.gov", dataset="3syk-w9eu", region="TX", group="contractor_company_name", key="contractor_company_name",
                           name="contractor_company_name", town="contractor_city", postcode="contractor_zip", phone="contractor_phone",
                           owner="contractor_full_name", where="contractor_phone is not null and issue_date > '{year_ago}'",
                           look=("contractor_trade", "contractor_company_name"), trades=_BUILDING),
}


# A trade or company word: the register put a business where the owner's name goes. Some values are cut off mid-word.
_TRADE = re.compile(r"\b(hvac|a/c|ac|air|airconditioning|heat(?:i\w*)?|cooling|plumb\w*|mechanic\w*|electric\w*|construct\w*|contra(?:ct\w*)?|"
                    r"renovat\w*|restorat\w*|refrig\w*|compan\w*|servic\w*|incorporated|city of|solutions|systems|theat(?:er|re))\b", re.I)
_SURNAME_FIRST = re.compile(r"([\w'-]+) (?:((?:jr|sr|ii|iii|iv)\.?) )?([\w'-]+) ([a-z])\.?", re.I)  # "Harris Glen J": the initial ends it


def _named(value: Any, business: str) -> Optional[str]:
    """The owner column of a register, written "Last, First" or "First Last". None when it holds an organisation."""
    text = str(value or "").strip()
    if not text or re.search(r"\b(foundation|association|church|school|center|centre|ministry|club)\b", text, re.I) or _TRADE.search(text) or sorted(text.lower().split()) == sorted(business.lower().split()):
        return None
    if m := _SURNAME_FIRST.fullmatch(text):
        text = " ".join(x for x in (m[3], m[4], m[1], m[2]) if x)
    return person(text, business) if "," in text else _officer(text)["owner_name"]


_CSLB_URL = "https://www.cslb.ca.gov/onlineservices/dataportal/ContractorList"
# words in the requested industry -> California licence class ("" = every contractor)
CSLB_CLASSES = {"plumb": "C36", "electric": "C10", "hvac": "C20", "heating": "C20", "roof": "C39", "paint": "C33", "landscap": "C27",
                "floor": "C15", "concrete": "C8", "mason": "C29", "fenc": "C13", "drywall": "C9", "cabinet": "C6", "glaz": "C17",
                "tile": "C54", "solar": "C46", "pool": "C53", "tree": "D49", "remodel": "B", "contractor": ""}


def _cslb_file() -> Optional[Path]:
    folder = os.getenv("LEADX_PLACES_DIR", "").strip()  # set on the server; without a folder to keep it in, the file is not fetched
    return Path(folder) / "cslb-licences.csv" if folder else None


def _form(page: str, target: str, extra: Optional[dict] = None) -> dict:
    hidden = re.findall(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', page)
    return {name: html.unescape(value) for name, value in hidden} | {"__EVENTTARGET": target, "__EVENTARGUMENT": ""} | (extra or {})


async def download_cslb() -> None:
    """California's licence board offers its whole list as one file behind a form (about 80 MB)."""
    path = _cslb_file()
    # Monthly is enough for a licence list, and it goes through the proxy like every other read.
    if not path or (path.exists() and time.time() - path.stat().st_mtime < 30 * 86400):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    async with egress.client(timeout=600, follow_redirects=True, headers={"User-Agent": "Acelune-Discovery/4.0"}) as c:
        page = (await c.get(_CSLB_URL)).text
        status = {"ctl00$MainContent$ddlStatus": "M"}
        page = (await c.post(_CSLB_URL, data=_form(page, "ctl00$MainContent$ddlStatus", status))).text
        async with c.stream("POST", _CSLB_URL, data=_form(page, "ctl00$MainContent$lbMasterCSV", status)) as r:
            r.raise_for_status()
            if "csv" not in r.headers.get("content-type", ""):
                raise ValueError("licence file not offered")
            with part.open("wb") as out:
                async for chunk in r.aiter_bytes():
                    out.write(chunk)
    part.replace(path)


def _cslb_rows(path: Path, code: str, city: str):
    with path.open(encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("PrimaryStatus") != "CLEAR" or (city and str(r.get("City") or "").upper() != city.upper()):
                continue
            if code and code not in {x.strip().replace("-", "") for x in str(r.get("Classifications(s)") or "").split("|")}:
                continue
            full, short = str(r.get("FullBusinessName") or ""), str(r.get("BusinessName") or "")
            # A sole owner trading under their own name is written both ways round in the two name columns.
            own = r.get("BusinessType") == "Sole Owner" and full and sorted(full.split()) == sorted(short.split())
            number = r.get("LicenseNo")
            yield _row("ca_contractors", number, f"https://www.cslb.ca.gov/OnlineServices/CheckLicenseII/LicenseDetail.aspx?LicNum={number}",
                       full or short, street=r.get("MailingAddress"), city=r.get("City"), region="CA", postcode=r.get("ZIPCode"),
                       phone=r.get("BusinessPhone"), owner=_officer(full)["owner_name"] if own else None, opened_at=_date(r.get("IssueDate")))


async def _california_contractors(c, industry, city, limit):
    code, path = _pick(CSLB_CLASSES, industry), _cslb_file()
    if code is None or not path or not path.exists():
        return []
    # Newest first, so a short limit keeps the businesses licensed last.
    return await asyncio.to_thread(heapq.nlargest, limit, _cslb_rows(path, code, city), lambda row: row.get("opened_at") or "")


_FL_URL = "https://www2.myfloridalicense.com/sto/file_download/extracts//CONSTRUCTIONLICENSE_1.csv"


def name_key(value: Any) -> str:
    """A business name as compared between sources: no legal ending, spaces or marks."""
    return re.sub(r"[\W_]", "", re.sub(r"\b(?:ltd|limited|llc|inc|pllc|pc|the)\b", "", str(value or "").lower()))


def _fl_file() -> Optional[Path]:
    folder = os.getenv("LEADX_PLACES_DIR", "").strip()
    return Path(folder) / "fl-licences.csv" if folder else None


async def download_fl() -> None:
    """Florida's construction licence list, about 50 MB, published weekly."""
    path = _fl_file()
    if not path or (path.exists() and time.time() - path.stat().st_mtime < 7 * 86400):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    async with egress.client(timeout=600, follow_redirects=True, headers={"User-Agent": "Acelune-Discovery/4.0"}) as c:
        async with c.stream("GET", _FL_URL) as r:
            r.raise_for_status()
            if "html" in r.headers.get("content-type", ""):
                raise ValueError("licence file not offered")
            with part.open("wb") as out:
                async for chunk in r.aiter_bytes():
                    out.write(chunk)
    part.replace(path)


@functools.lru_cache(maxsize=1)
def _fl_owners(path: Path, changed: float) -> dict:
    """(business name, postcode or town) -> the licence holder, or None when two people hold licences for it."""
    owners: dict = {}
    with path.open(encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.reader(f):  # no header row; 13 and 14 are the licence status, current and active
            if len(r) < 15 or not r[3].strip() or r[13:15] != ["C", "A"]:
                continue
            business, holder = name_key(r[3]), person(r[2], r[3])
            if not business or not holder:
                continue
            for place in (r[10][:5], r[8].strip().lower()):
                if owners.setdefault((business, place), holder) != holder:
                    owners[(business, place)] = None
    return owners


def add_florida_owners(raws: list[dict]) -> None:
    """Names the licence holder on Florida businesses already found. The list has no phone, so it adds no business."""
    path = _fl_file()
    wanted = [r for r in raws if not r.get("owner_name") and str(r.get("region") or "").upper().endswith("FL")]
    if not wanted or not path or not path.exists():
        return
    owners = _fl_owners(path, path.stat().st_mtime)
    for raw in wanted:
        business = name_key(raw.get("name"))
        zips = re.findall(r"\b\d{5}\b", f"{raw.get('address') or ''} {raw.get('postcode') or ''}")
        holder = owners.get((business, zips[-1] if zips else "")) or owners.get((business, str(raw.get("city") or "").lower()))
        if business and holder:
            raw["owner_name"], raw["owner_title"] = holder, "licence holder"


def _open_register(source: str):
    spec = OPEN[source]

    async def read(c, industry, city, limit):
        words = _pick(TYPE_WORDS, industry)
        if not words or (spec.get("trades") and not _pick(dict.fromkeys(spec["trades"], True), industry)):
            return []
        clauses = [spec["where"].format(year_ago=time.strftime("%Y-%m-%d", time.gmtime(time.time() - 365 * 86400)))] if spec.get("where") else []
        if city:
            if spec.get("only"):
                if city.lower() != spec["only"]:
                    return []
            else:
                clauses.append(f"upper({spec['town']})={_quote(city.upper())}")
        if not (spec.get("trades") and _pick({"contractor": True}, industry) and words == TYPE_WORDS["contractor"]):  # every row is a contractor
            clauses.append("(" + " or ".join(f"upper({column}) like {_quote('%' + word + '%')}" for column in spec["look"] for word in words) + ")")
        query = {"where": " and ".join(clauses) or "1=1", "limit": str(limit)}
        columns = [spec[k] for k in ("name", "legal", "street", "town", "postcode", "phone", "email", "owner", "opened") if spec.get(k)]
        if group := spec.get("group"):
            # "max_": an alias equal to a column name would make the service read that column in WHERE as the total.
            query |= {"select": ", ".join([group, *(f"max({x}) as max_{x}" for x in columns if x != group)]), "group": group, "order": group}
        out = []
        for r in await _get(c, spec["host"], spec["dataset"], **query):
            at = lambda k: r.get(spec.get(k) or "") or r.get(f"max_{spec.get(k)}")
            name = at("name") or at("legal")
            street = str(at("street") or "").split(",")[0]  # some registers put the city and state in the street
            out.append(_row(source, at("key"), f"https://{spec['host']}/d/{spec['dataset']}", name, street=street,
                            city=at("town") or str(spec.get("only") or "").title() or None, region=spec["region"], postcode=at("postcode"), phone=at("phone"),
                            email=at("email"), owner=_named(at("owner"), str(name or "")), opened_at=_date(at("opened"))))
        return out

    read.__name__ = "_" + source
    return read


_FOOD_TYPES = {"restaurant": 1, "cafe": 1, "coffee": 1, "takeaway": 7843, "pub": 7844, "bar": 7844, "hotel": 7842}


async def _uk_food(c, industry, city, limit):
    """The UK food hygiene register (Open Government Licence), asked town by town."""
    # whole words only: "bar" must not match "barber"
    kind = next((v for k, v in _FOOD_TYPES.items() if re.search(rf"\b{k}s?\b", industry.lower())), None)
    if not kind or not city:
        return []
    out: list[dict] = []
    page, pages = 1, 1
    while page <= pages and len(out) < limit:
        r = await c.get("https://api.ratings.food.gov.uk/Establishments", headers={"x-api-version": "2", "Accept": "application/json"},
                        params={"address": city, "businessTypeId": str(kind), "pageSize": "1000", "pageNumber": str(page)})
        r.raise_for_status()
        got = r.json()
        pages = int((got.get("meta") or {}).get("totalPages") or 1)
        out += [_row("uk_food", e.get("FHRSID"), f"https://ratings.food.gov.uk/business/{e.get('FHRSID')}", e.get("BusinessName"),
                     street=e.get("AddressLine1") or e.get("AddressLine2"), city=city, postcode=e.get("PostCode"), phone=e.get("Phone") or None,
                     category=e.get("BusinessType")) for e in got.get("establishments") or []]
        page += 1
    return out[:limit]


async def check_registers() -> dict[str, str]:
    """Ask each open register for one row, so a moved or closed one shows on the route page."""
    async with egress.client(timeout=60) as client:
        async def one(spec: dict) -> str:
            try:
                await _get(client, spec["host"], spec["dataset"], limit="1")
                return ""
            except Exception as exc:
                return type(exc).__name__
        errors = await asyncio.gather(*(one(spec) for spec in OPEN.values()))
    results = dict(zip(OPEN, errors))
    if _cslb_file():
        try:
            await download_cslb()
            results["ca_contractors"] = ""
        except Exception as exc:
            results["ca_contractors"] = type(exc).__name__
    if _fl_file():
        try:
            await download_fl()
            results["fl_contractors"] = ""
        except Exception as exc:
            results["fl_contractors"] = type(exc).__name__
    return results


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
    ("Oregon contractors", "US: Oregon", "Contractors", "phone owner"),
    ("Orlando licences", "US: Orlando", "Most trades", "phone owner"),
    ("New Orleans licences", "US: New Orleans", "Most trades", "phone owner"),
    ("New York public works", "US: New York", "Contractors", "phone"),
    ("San Diego permits", "US: San Diego County", "Contractors", "phone email owner"),
    ("Austin permits", "US: Austin", "Contractors", "phone owner"),
    ("California contractors", "US: California", "Contractors", "phone owner"),
    ("Florida construction licences", "US: Florida", "Contractors", "owner"),
    ("UK food hygiene register", "United Kingdom", "Restaurants, pubs, takeaways, hotels", ""),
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
        return world_registers.sources(country, region) + [_care_quality, _uk_food]
    if country != "US":
        return world_registers.sources(country, region)
    by_state = {"WA": [_washington_contractors, _seattle], "PA": [_pennsylvania_childcare], "NY": [_new_york_childcare]}
    for source, spec in OPEN.items():
        by_state.setdefault(spec["region"], []).append(_open_register(source))
    by_state.setdefault("CA", []).append(_california_contractors)
    local = by_state.get(region.upper(), []) if region else [f for fs in by_state.values() for f in fs]
    return local + [_trucking((region or "").upper())]


async def register_places(industry: str, country: str, region: Optional[str] = None, city: Optional[str] = None, *, limit: int = MAX_ROWS) -> list[dict]:
    """Rows from every register that covers the search. One that fails is logged and left out."""
    sources = _sources(country, region)
    if not sources or os.getenv("LEADX_REGISTERS", "1") == "0":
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
