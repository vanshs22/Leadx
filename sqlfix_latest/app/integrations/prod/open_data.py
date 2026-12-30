"""Overture Maps Places (open data, no key): businesses with phone/website/email/socials by bbox.

Queried directly from Overture's public parquet files over plain HTTPS through DuckDB, so there is no per-lead cost and
no result window. Overture is a conflation of Meta, Microsoft, Foursquare and other public sources;
treat its contact fields as hints that the enrichment stage still verifies.

Env: OVERTURE_RELEASE (default: latest from the STAC catalog), OVERTURE_MIN_CONFIDENCE (0.5),
     OVERTURE_MAX_ROWS (5000), LEADX_DUCKDB_HOME (writable dir for the httpfs extension cache).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import threading
import time
from typing import Any, Optional

import httpx

from app.integrations.prod import area as area_shapes
from app.integrations.prod import egress
from app.integrations.prod.geonix_client import live_calls_allowed

logger = logging.getLogger("lead_engine.open_data")

# industry keyword -> Overture taxonomy.primary / category fragments (ilike, '_' separated)
TAXONOMY = {
    "dental": ["dentist", "dental", "orthodont", "endodont", "periodont"],
    "medspa": ["medical_spa", "med_spa", "day_spa", "aesthetic", "skin_care"],
    "salon": ["hair_salon", "beauty_salon", "nail_salon", "barber"],
    "gym": ["gym", "fitness", "yoga", "pilates", "sports_club"],
    "plumbing": ["plumb"],
    "hvac": ["hvac", "heating", "air_condition"],
    "roofing": ["roofing"],
    "lawyer": ["lawyer", "law_firm", "attorney", "legal"],
    "wellness": ["chiropract", "massage", "acupunct", "wellness", "physical_therapy"],
    "saas": ["software", "computer", "it_service", "internet"],
}
# Category fragments confirmed against the live Overture release (Austin bbox). Keyed by industry_terms.canonical() with spaces removed.
TAXONOMY_EXTRA = {
    "electrician": ["electrician"], "landscaper": ["landscaping", "lawn", "tree_service"], "cleaning": ["cleaning_service", "home_cleaning", "janitorial"],
    "pestcontrol": ["pest_control"], "painter": ["painting"], "generalcontractor": ["contractor", "home_improvement"], "flooring": ["flooring"],
    "locksmith": ["locksmith"], "veterinarian": ["veterinarian", "animal_hospital"], "realestate": ["real_estate_agent", "real_estate_service"],
    "accountant": ["accountant", "tax_service"], "insurance": ["insurance_agency"], "marketingagency": ["marketing_agency", "advertising_agency", "web_designer"],
    "itservices": ["it_service", "computer_repair"], "towing": ["towing_service"], "photographer": ["photography_service", "photographer"],
    "daycare": ["child_care", "day_care", "preschool"], "restaurant": ["restaurant"], "chiropractor": ["chiropract"], "dentist": ["dentist", "dental"],
}
_ALIASES = {"dentist": "dental", "dentists": "dental", "dental clinic": "dental", "med spa": "medspa", "medical spa": "medspa",
            "hair salon": "salon", "fitness": "gym", "plumber": "plumbing", "roofer": "roofing", "law firm": "lawyer",
            "attorney": "lawyer", "hvac contractor": "hvac", "software": "saas"}

# A business filed as something broader but named for the trade ("Acme Plumbing & Heating" under heating) does that work.
# Only service categories: a plumbing supply store is not a plumber.
_NAMED = {"plumbing": "plumb", "roofing": "roof", "electrician": "electric", "painter": "paint", "flooring": "floor"}
_SERVICE_CATEGORIES = ("contractor", "home_service", "building_or_construction_service", "hvac_service", "water_heater_installation_repair", "handyman")

_release_cache: dict[str, tuple[str, float]] = {}
_query_cache: dict[tuple, tuple[float, list[dict]]] = {}  # same city asked again within an hour is instant


def _trade_key(industry: str) -> str:
    from app.integrations.prod.industry_terms import canonical
    key = (industry or "").strip().lower()
    return _ALIASES.get(key) or _ALIASES.get(canonical(key)) or canonical(key).replace(" ", "")


def taxonomy_terms(industry: str) -> list[str]:
    from app.integrations.prod.industry_terms import canonical
    key = _trade_key(industry)
    if key in TAXONOMY:
        return TAXONOMY[key]
    extra = TAXONOMY_EXTRA.get(canonical(industry).replace(" ", ""))
    if extra:
        return extra
    # Unknown vertical: its own name as a taxonomy fragment ("pet groomer" -> pet_groomer). Splitting a multi-word name into single words
    # matched unrelated categories ("lawn care" -> %care% -> healthcare), so only a one-word industry is also tried as a bare word.
    all_words = [w for w in re.split(r"[^a-z0-9]+", (industry or "").lower()) if w]
    if not all_words:
        return []
    return list(dict.fromkeys(["_".join(all_words)] + ([all_words[0]] if len(all_words) == 1 and len(all_words[0]) > 3 else [])))


async def latest_release() -> str:
    """The newest map data release. Old releases are removed after about two months, so it is asked for again daily."""
    if os.getenv("OVERTURE_RELEASE"):
        return os.environ["OVERTURE_RELEASE"]
    release, at = _release_cache.get("r", ("", 0.0))
    if release and time.monotonic() - at < 86_400:
        return release
    try:
        async with egress.client(timeout=15) as c:
            release = (await c.get("https://stac.overturemaps.org/catalog.json")).json()["latest"]
    except Exception as exc:
        logger.warning("overture release lookup failed (%s); listing the data bucket", type(exc).__name__)
        try:
            release = await asyncio.to_thread(_newest_in_bucket)
        except Exception as again:  # not remembered, so the next call asks again
            logger.warning("overture bucket listing failed (%s)", type(again).__name__)
            return release or "2026-12-16.0"
    _release_cache["r"] = (release, time.monotonic())
    return release


def _newest_in_bucket() -> str:
    r = httpx.get(_BUCKET, params={"list-type": "2", "prefix": "release/", "delimiter": "/"}, timeout=20)
    r.raise_for_status()
    return max(re.findall(r"<Prefix>release/(\d{4}-\d{2}-\d{2}\.\d+)/", r.text))


_BUCKET = "https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/"
_files_cache: dict[str, list[str]] = {}


def _files(release: str) -> list[str]:
    """Parquet URLs of one release. Read without s3://, because DuckDB signs s3:// with any AWS keys in the environment
    (such as our SES keys) and the public bucket then answers 403."""
    if release not in _files_cache:
        r = httpx.get(_BUCKET, params={"list-type": "2", "prefix": f"release/{release}/theme=places/type=place/"}, timeout=20)
        r.raise_for_status()
        keys = re.findall(r"<Key>([^<]+\.parquet)</Key>", r.text)
        if not keys:
            raise RuntimeError(f"no Overture places files for release {release}")
        _files_cache[release] = [_BUCKET + k for k in keys]
    return _files_cache[release]


def _connect():
    import duckdb
    home = os.getenv("LEADX_DUCKDB_HOME") or os.path.join(tempfile.gettempdir(), "leadx_duckdb")
    os.makedirs(home, exist_ok=True)
    con = duckdb.connect(config={"home_directory": home, "extension_directory": home})
    con.execute("INSTALL httpfs; LOAD httpfs; SET threads=16;")
    return con


def _query(release: str, bbox: tuple[float, float, float, float], terms: list[str], limit: int, min_conf: float) -> list[dict]:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):  # used in the bucket path
        raise ValueError("invalid Overture release")
    con = _connect()
    try:
        south, west, north, east = bbox
        like = " OR ".join(["taxonomy.primary ILIKE ?"] * len(terms)) or "FALSE"
        sql = f"""
            SELECT id, names.primary AS name, confidence,
                   phones[1] AS phone, websites[1] AS website, emails[1] AS email, socials AS socials,
                   addresses[1].freeform AS street, addresses[1].locality AS city, addresses[1].region AS region,
                   addresses[1].postcode AS postcode, addresses[1].country AS country,
                   taxonomy.primary AS category, operating_status AS status
            FROM read_parquet(?)
            WHERE bbox.xmin BETWEEN ? AND ? AND bbox.ymin BETWEEN ? AND ?
              AND ({like}) AND confidence >= ?
            LIMIT ?"""
        rows = con.execute(sql, [_files(release), west, east, south, north, *[f"%{t}%" for t in terms], min_conf, limit]).fetchall()
        cols = [d[0] for d in con.description]
    finally:
        con.close()
    return [dict(zip(cols, r)) for r in rows]


async def _query_all(release: str, bbox: tuple, terms: list[str], limit: int, min_conf: float, depth: int = 0) -> list[dict]:
    """A dense city fills the row limit and the rest is silently lost: ask again per quarter (at most twice)."""
    rows = await asyncio.to_thread(_query, release, bbox, terms, limit, min_conf)
    if len(rows) < limit or depth >= 2:
        return rows
    south, west, north, east = bbox
    lat, lon = (south + north) / 2, (west + east) / 2
    quarters = ((south, west, lat, lon), (south, lon, lat, east), (lat, west, north, lon), (lat, lon, north, east))
    found = {r["id"]: r for r in rows}
    for part in quarters:  # one at a time: each query already runs 16 threads
        found.update({r["id"]: r for r in await _query_all(release, part, terms, limit, min_conf, depth + 1)})
    return list(found.values())


async def overture_places(industry: str, location: str, *, bbox: Optional[tuple] = None) -> list[dict]:
    """Raw business dicts for _normalize(): name/phone/website/address/id plus email/socials/confidence."""
    terms = taxonomy_terms(industry)
    if not terms:
        return []
    if bbox is None:
        from app.integrations.prod.exhaustive_discovery import _geocode
        bbox = await _geocode(location)
    if not bbox:
        return []
    release = await latest_release()
    limit = int(os.getenv("OVERTURE_MAX_ROWS", "5000"))
    ckey = (release, tuple(round(x, 3) for x in bbox), tuple(terms))
    hit = _query_cache.get(ckey)
    if hit and time.time() - hit[0] < float(os.getenv("OVERTURE_CACHE_SECONDS", "3600")):
        return [dict(r) for r in hit[1]]
    min_conf = float(os.getenv("OVERTURE_MIN_CONFIDENCE", "0.5"))
    rows = await _query_all(release, bbox, terms, limit, min_conf)
    out: list[dict[str, Any]] = []
    for r in sorted(rows, key=lambda x: -(x.get("confidence") or 0)):
        if not r.get("name") or str(r.get("status") or "open").lower() in {"closed", "permanently_closed"}:
            continue
        address = ", ".join(str(r[k]) for k in ("street", "city", "region", "postcode") if r.get(k))
        out.append({"name": r["name"], "phone": r.get("phone"), "website": r.get("website"), "address": address,
                    "id": f"overture:{r['id']}", "email": r.get("email"), "socials": list(r.get("socials") or []),
                    "confidence": r.get("confidence"), "category": r.get("category"), "overture_release": release})
    _query_cache[ckey] = (time.time(), [dict(r) for r in out])
    return out


_COUNTRY_SCANS = threading.Semaphore(int(os.getenv("LEADX_COUNTRY_SCANS", "2")))  # each reads a whole country with up to 2 GB
_HAS = {"phone": "phones[1] IS NOT NULL", "email": "emails[1] IS NOT NULL", "website": "websites[1] IS NOT NULL"}


def _country_where(industry: str, country: str, region: Optional[str], city: Optional[str], contact: str,
                   area: Optional[area_shapes.Area] = None) -> tuple[str, list[Any]]:
    terms = taxonomy_terms(industry)
    if not terms:
        raise ValueError("unknown industry")
    kinds = " OR ".join(["taxonomy.primary ILIKE ?"] * len(terms))
    args: list[Any] = [country, *[f"%{t}%" for t in terms]]
    word = _NAMED.get(_trade_key(industry))
    if word:
        kinds += f" OR (taxonomy.primary IN ({', '.join('?' * len(_SERVICE_CATEGORIES))}) AND names.primary ILIKE ?)"
        args += [*_SERVICE_CATEGORIES, f"%{word}%"]
    where = ["addresses[1].country = ?", f"({kinds})", "confidence >= ?",
             "names.primary IS NOT NULL", "coalesce(operating_status, 'open') NOT IN ('closed', 'permanently_closed')"]
    args.append(float(os.getenv("OVERTURE_MIN_CONFIDENCE", "0.5")))
    inside, more = _inside_where(country, region, city, area)
    where += inside
    args += more
    if contact in _HAS:
        where.append(_HAS[contact])
    return " AND ".join(where), args


def _inside_where(country: str, region: Optional[str], city: Optional[str], area: Optional[area_shapes.Area]) -> tuple[list[str], list[Any]]:
    """The part of the filter that says where, for any trade."""
    where: list[str] = []
    args: list[Any] = []
    if region:  # stored as "US-TX" and, for some rows, "TX"
        where.append("upper(addresses[1].region) IN (?, ?)")
        args += [f"{country}-{region.upper()}", region.upper()]
    if city and area and area.rings:  # by where it is: an address can say Brooklyn or Astoria and still be in New York
        where.append(area.sql())
    elif city and area:  # only a box is known (a neighbourhood): what is inside it, and what is addressed to it
        where.append(f"(({area.sql()}) OR lower(addresses[1].locality) = ?)")
        args.append(city.strip().lower())
    elif city:
        where.append("lower(addresses[1].locality) = ?")
        args.append(city.strip().lower())
    return where, args


_POSTCODE = {"US": re.compile(r"\d{5}"), "GB": re.compile(r"[A-Z]{1,2}\d[A-Z\d]?")}
_sub_places: dict[tuple, tuple[list[str], list[tuple[str, str]]]] = {}


async def sub_places(industry: str, country: str, region: Optional[str] = None, city: Optional[str] = None) -> tuple[list[str], list[tuple[str, str]]]:
    """Every town, neighbourhood and (town, postcode) inside an order's state or city, those with most of this trade first.
    A search stops at about a hundred answers, so each of these is asked for on its own. Empty when it cannot be read."""
    # shortcut: nothing for a whole country (tens of thousands of places), its states are ordered one by one; the map data still covers all of it.
    if not (region or city) or not live_calls_allowed():
        return [], []
    try:
        trade, trade_args = _country_where(industry, country, None, None, "any")
        area = await area_shapes.resolve(country, region, city)
        inside, args = _inside_where(country, region, city, area)
        release = await latest_release()
        key = (release, industry.strip().lower(), country, (region or "").upper(), (city or "").strip().lower())
        if key in _sub_places:
            return _sub_places[key]
        rows = await asyncio.to_thread(_country_sql, f"""
            SELECT mode(addresses[1].locality), split_part(split_part(upper(trim(coalesce(addresses[1].postcode, ''))), ' ', 1), '-', 1),
                   count(*) FILTER ({trade}), count(*)
            FROM {{places}} WHERE {' AND '.join(['addresses[1].country = ?', *inside])}
            GROUP BY lower(addresses[1].locality), 2 ORDER BY 3 DESC, 4 DESC""", [*trade_args, country, *args], release, country)
    except Exception as exc:  # the order still searches the place as a whole
        logger.warning("sub-places not listed: %s", type(exc).__name__)
        return [], []
    pattern = _POSTCODE.get(country)
    sizes: dict[str, int] = {}
    zips: dict[str, str] = {}
    for town, code, _trade, total in rows:
        town = str(town or "").strip()
        if town:
            sizes[town.title()] = sizes.get(town.title(), 0) + total
        if town and pattern and pattern.fullmatch(code or "") and total >= 3:  # one or two rows is a typing mistake
            zips.setdefault(code, town.title())
    own = (city or "").strip().lower()
    named = [n.title() for n in (area.names[1:] if area else ())] + [t for t, n in sizes.items() if n >= 3]
    towns = list({t.lower(): t for t in named if t.lower() != own}.values())
    _sub_places[key] = found = (towns, [(town, code) for code, town in zips.items()])
    return found


_BUILD = threading.Lock()


def _country_files(release: str, country: str) -> list[str]:
    """With LEADX_PLACES_DIR set, one local file per country: made on first use in about the time of one remote search (US: 40 s, 1.4 GB),
    after that a search takes 2 to 3 seconds instead of 50. Without it, or when the copy cannot be made, the public files."""
    folder = os.getenv("LEADX_PLACES_DIR")
    if not folder:
        return _files(release)
    if not re.fullmatch(r"[A-Z]{2}", country) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise ValueError("invalid country or release")
    path = os.path.join(folder, f"{country}-{release}.parquet")
    with _BUILD:
        if not os.path.exists(path):
            part = f"{path}.{os.getpid()}.part"
            try:
                os.makedirs(folder, exist_ok=True)
                _run(f"""COPY (SELECT id, struct_pack("primary" := names.primary) AS names, confidence, phones, websites, emails, socials, addresses[1:1] AS addresses,
                                struct_pack("primary" := taxonomy.primary) AS taxonomy, operating_status, struct_pack(xmin := bbox.xmin, ymin := bbox.ymin) AS bbox
                         FROM read_parquet(?) WHERE addresses[1].country = ? AND names.primary IS NOT NULL) TO '{part.replace("'", "''")}' (FORMAT parquet, COMPRESSION zstd)""",
                     [_files(release), country])
                os.replace(part, path)  # other processes see the whole file or none
                for old in os.listdir(folder):
                    if re.fullmatch(country + r"-\d{4}-\d{2}-\d{2}\.\d+\.parquet", old) and old < os.path.basename(path):
                        os.remove(os.path.join(folder, old))
            except Exception as exc:
                logger.warning("local copy of %s could not be made: %s", country, type(exc).__name__)
                if os.path.exists(part):
                    os.remove(part)
                return _files(release)
    return [path]


def _run(sql: str, args: list[Any]) -> list[tuple]:
    with _COUNTRY_SCANS:
        con = _connect()
        try:
            con.execute("SET memory_limit='2GB'; SET enable_progress_bar=false; SET preserve_insertion_order=false")
            return con.execute(sql, args).fetchall()
        finally:
            con.close()


def _country_sql(sql: str, args: list[Any], release: str, country: str) -> list[tuple]:
    """``sql`` reads ``{places}``."""
    files = _country_files(release, country)
    return _run(sql.replace("{places}", "read_parquet([" + ", ".join("'" + f.replace("'", "''") + "'" for f in files) + "])"), args)


async def count_country(industry: str, country: str, region: Optional[str] = None, city: Optional[str] = None) -> dict[str, int]:
    """How many open businesses exist, and how many list each contact type."""
    where, args = _country_where(industry, country, region, city, "any", await area_shapes.resolve(country, region, city))
    release = await latest_release()
    row = (await asyncio.to_thread(_country_sql, f"SELECT count(*), {', '.join(f'count(*) FILTER ({_HAS[k]})' for k in _HAS)} FROM {{places}} WHERE {where}",
                                   args, release, country))[0]
    return dict(zip(("total", *_HAS), row))


async def country_places(industry: str, country: str, region: Optional[str] = None, city: Optional[str] = None,
                         contact: str = "any", *, offset: int = 0, limit: int = 1000) -> list[dict]:
    """One page of a country, the most reachable businesses first. The order is fixed within a release, so pages do not overlap."""
    where, args = _country_where(industry, country, region, city, contact, await area_shapes.resolve(country, region, city))
    release = await latest_release()
    rows = await asyncio.to_thread(_country_sql, f"""
        SELECT id, names.primary, confidence, phones[1], websites[1], emails[1], socials, addresses[1].freeform,
               addresses[1].locality, addresses[1].region, addresses[1].postcode, taxonomy.primary
        FROM {{places}} WHERE {where}
        ORDER BY {' + '.join(f'({v})::int' for v in _HAS.values())} DESC, confidence DESC, id LIMIT ? OFFSET ?""",
        [*args, limit, offset], release, country)
    keys = ("id", "name", "confidence", "phone", "website", "email", "socials", "street", "city", "region", "postcode", "category")
    return [dict(zip(keys, r)) for r in rows]


# Businesses that buy the same things as the key. Only offered to the customer, never delivered without a click.
RELATED = {
    "dentist": ("medspa", "chiropractor", "optometrist"), "medspa": ("salon", "gym", "wellness"), "salon": ("medspa", "gym"),
    "gym": ("wellness", "chiropractor"), "plumber": ("hvac", "electrician", "general contractor"), "hvac": ("plumber", "electrician", "roofer"),
    "electrician": ("hvac", "plumber", "general contractor"), "roofer": ("general contractor", "painter", "hvac"), "painter": ("flooring", "general contractor", "roofer"),
    "general contractor": ("roofer", "painter", "flooring"), "flooring": ("painter", "general contractor"), "landscaper": ("pest control", "general contractor", "cleaning"),
    "cleaning": ("pest control", "landscaper"), "pest control": ("cleaning", "landscaper"), "lawyer": ("accountant", "insurance", "real estate"),
    "accountant": ("lawyer", "insurance", "real estate"), "insurance": ("accountant", "real estate", "lawyer"), "real estate": ("insurance", "lawyer", "general contractor"),
    "restaurant": ("bakery", "bar", "caterer"), "chiropractor": ("wellness", "gym", "dentist"), "veterinarian": ("pet groomer", "pet store"),
    "auto repair": ("towing", "car wash", "tire shop"), "marketing agency": ("it services", "photographer"), "it services": ("marketing agency", "saas"),
}


async def more_places(industry: str, country: str, region: Optional[str] = None, city: Optional[str] = None) -> dict[str, list[dict]]:
    """Where to go on when a search is used up: the nearest cities (or states) with the same industry, and related industries in the same place."""
    from app.integrations.prod.industry_terms import canonical
    release = await latest_release()
    nearby: list[dict] = []
    area = await area_shapes.resolve(country, region, city)
    if city or region:
        where, args = _country_where(industry, country, None, None, "any")
        place = "addresses[1].locality" if city else "''"
        rows = await asyncio.to_thread(_country_sql, f"""
            SELECT mode({place}), upper(replace(coalesce(addresses[1].region, ''), ?, '')) AS r, count(*), avg(bbox.xmin), avg(bbox.ymin)
            FROM {{places}} WHERE {where} GROUP BY lower({place}), r""", [f"{country}-", *args], release, country)
        nearby = nearest(rows, (region or "").upper(), (city or "").strip().lower())
    names = [n for n in RELATED.get(canonical(industry), ()) if taxonomy_terms(n)]
    related: list[dict] = []
    if names:
        parts, args = [], []
        for name in names:
            where, more = _country_where(name, country, region, city, "any", area)
            parts.append(f"count(*) FILTER ({where})")
            args += more
        row = (await asyncio.to_thread(_country_sql, f"SELECT {', '.join(parts)} FROM {{places}} WHERE addresses[1].country = ?", [*args, country], release, country))[0]
        related = [{"vertical": n, "total": c} for n, c in sorted(zip(names, row), key=lambda x: -x[1]) if c]
    return {"nearby": nearby, "related": related}


def nearest(rows: list[tuple], region: str, city: str, keep: int = 5) -> list[dict]:
    """(place, region, count, lon, lat) rows -> places close by, large and near ones first."""
    from math import cos, hypot, radians
    here = [r for r in rows if (not city or (r[0] or "").lower() == city) and (not region or r[1] == region)]
    if not here:
        return []
    lon, lat = max(here, key=lambda r: r[2])[3:5]
    far = lambda r: hypot((r[3] - lon) * cos(radians(lat)), r[4] - lat) * 111  # noqa: E731  km, good enough at this scale
    others = [r for r in rows if r not in here and r[2] >= 10 and (r[0] if city else r[1]) and far(r) <= (150 if city else 1500)]
    out: dict[str, dict] = {}
    for r in sorted(others, key=lambda r: -r[2] / (far(r) + 20)):  # outside the US one town can be listed with and without its region
        out.setdefault((r[0] or r[1]).lower(), {"city": r[0] or None, "region": r[1] or None, "total": r[2], "km": round(far(r))})
    return list(out.values())[:keep]
