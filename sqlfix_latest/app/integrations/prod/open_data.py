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

_release_cache: dict[str, str] = {}
_query_cache: dict[tuple, tuple[float, list[dict]]] = {}  # same city asked again within an hour is instant


def taxonomy_terms(industry: str) -> list[str]:
    key = (industry or "").strip().lower()
    key = _ALIASES.get(key, key.replace(" ", ""))
    if key in TAXONOMY:
        return TAXONOMY[key]
    from app.integrations.prod.industry_terms import canonical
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
    if os.getenv("OVERTURE_RELEASE"):
        return os.environ["OVERTURE_RELEASE"]
    if "r" not in _release_cache:
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                _release_cache["r"] = (await c.get("https://stac.overturemaps.org/catalog.json")).json()["latest"]
        except Exception as exc:
            logger.warning("overture release lookup failed (%s); using pinned fallback", type(exc).__name__)
            _release_cache["r"] = "2026-10-21.0"
    return _release_cache["r"]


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


def _country_where(industry: str, country: str, region: Optional[str], city: Optional[str], contact: str) -> tuple[str, list[Any]]:
    terms = taxonomy_terms(industry)
    if not terms:
        raise ValueError("unknown industry")
    where = ["addresses[1].country = ?", "(" + " OR ".join(["taxonomy.primary ILIKE ?"] * len(terms)) + ")", "confidence >= ?",
             "names.primary IS NOT NULL", "coalesce(operating_status, 'open') NOT IN ('closed', 'permanently_closed')"]
    args: list[Any] = [country, *[f"%{t}%" for t in terms], float(os.getenv("OVERTURE_MIN_CONFIDENCE", "0.5"))]
    if region:  # stored as "US-TX" and, for some rows, "TX"
        where.append("upper(addresses[1].region) IN (?, ?)")
        args += [f"{country}-{region.upper()}", region.upper()]
    if city:
        where.append("lower(addresses[1].locality) = ?")
        args.append(city.strip().lower())
    if contact in _HAS:
        where.append(_HAS[contact])
    return " AND ".join(where), args


def _country_sql(sql: str, args: list[Any]) -> list[tuple]:
    with _COUNTRY_SCANS:
        con = _connect()
        try:
            con.execute("SET memory_limit='2GB'")
            return con.execute(sql, args).fetchall()
        finally:
            con.close()


async def count_country(industry: str, country: str, region: Optional[str] = None, city: Optional[str] = None) -> dict[str, int]:
    """How many open businesses exist, and how many list each contact type. Reads a whole country in about 15 to 30 seconds."""
    where, args = _country_where(industry, country, region, city, "any")
    release = await latest_release()
    row = (await asyncio.to_thread(_country_sql, f"SELECT count(*), {', '.join(f'count(*) FILTER ({_HAS[k]})' for k in _HAS)} FROM read_parquet(?) WHERE {where}",
                                   [await asyncio.to_thread(_files, release), *args]))[0]
    return dict(zip(("total", *_HAS), row))


async def country_places(industry: str, country: str, region: Optional[str] = None, city: Optional[str] = None,
                         contact: str = "any", *, offset: int = 0, limit: int = 1000) -> list[dict]:
    """One page of a country, the most reachable businesses first. The order is fixed within a release, so pages do not overlap."""
    where, args = _country_where(industry, country, region, city, contact)
    release = await latest_release()
    rows = await asyncio.to_thread(_country_sql, f"""
        SELECT id, names.primary, confidence, phones[1], websites[1], emails[1], socials, addresses[1].freeform,
               addresses[1].locality, addresses[1].region, addresses[1].postcode, taxonomy.primary
        FROM read_parquet(?) WHERE {where}
        ORDER BY {' + '.join(f'({v})::int' for v in _HAS.values())} DESC, confidence DESC, id LIMIT ? OFFSET ?""",
        [await asyncio.to_thread(_files, release), *args, limit, offset])
    keys = ("id", "name", "confidence", "phone", "website", "email", "socials", "street", "city", "region", "postcode", "category")
    return [dict(zip(keys, r)) for r in rows]
