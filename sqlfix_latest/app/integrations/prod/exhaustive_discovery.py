"""Exhaustive, multi-source discovery.

This module deliberately does NOT use a fixed "100/500 leads per location" ceiling.
Discovery completeness comes from:
  * query expansion
  * geographic tiling / subdivision
  * provider pagination until exhaustion
  * independent source adapters
  * canonical entity resolution after collection

"Exhaustive" means exhaustive relative to the enabled data sources and their
published coverage/API limits; no third-party provider can guarantee every
business on earth.
"""
from __future__ import annotations

from app.integrations.prod import egress
from app.services.aio import to_async
import asyncio
import logging
import math
import os
import re
import time
from typing import Any, Optional

import httpx

from app.integrations.prod.key_pool import with_key_rotation, KeyPoolExhausted
from app.integrations.prod.utils import normalize_phone, to_e164, extract_domain, fingerprint, _parse_phone
from app.integrations.prod.discovery_runtime import annotate_route_result, route_cell_id, route_page, RouteBatch, typed_route_error, stable_route_dedupe

logger = logging.getLogger("lead_engine.exhaustive_discovery")

# /places pages deep, 10 per page (verified live to page 8+). /maps gives 20 on page 1 and nothing on page 2+, so it cannot be paged.
SERPER_BASE = os.getenv("SERPER_BASE_URL", "https://google.serper.dev").rstrip("/")  # a test stand-in can take its place
SERPER_MAPS = SERPER_BASE + "/places"
SERPER_SEARCH = "https://google.serper.dev/search"
OVERPASS_URL = os.getenv("OVERPASS_URL", "https://overpass-api.de/api/interpreter")
# Mirrors tried in order; Overpass answers 406 to clients with no User-Agent, so every call sends HTTP_HEADERS.
OVERPASS_URLS = [u.strip() for u in os.getenv("OVERPASS_URLS", f"{OVERPASS_URL},https://overpass.kumi.systems/api/interpreter,https://overpass.private.coffee/api/interpreter,https://maps.mail.ru/osm/tools/overpass/api/interpreter").split(",") if u.strip()]
HTTP_HEADERS = {"User-Agent": os.getenv("LEADX_HTTP_UA", "Acelune/1.0 (+contact)"), "Accept": "application/json"}
# Public Overpass mirrors are flaky (one answers in 6 s, another times out, the best flips between 200 and 502),
# so the query is raced against every healthy mirror and a failed mirror sits out a cooldown instead of being banned for good.
_mirror_down_until: dict[str, float] = {}
MIRROR_COOLDOWN_S = float(os.getenv("OVERPASS_MIRROR_COOLDOWN_S", "300"))


async def _overpass_post(client: httpx.AsyncClient, query: str) -> dict:
    """POST to all healthy mirrors at once; the first 200 wins and the rest are cancelled."""
    now = time.monotonic()
    live = [u for u in OVERPASS_URLS if _mirror_down_until.get(u, 0.0) <= now]
    if not live:  # every mirror just failed: fall through to the Nominatim fallback now instead of re-waiting on all of them each round
        raise RuntimeError("overpass_all_mirrors_cooling_down")

    async def one(url: str) -> tuple[str, dict]:
        try:
            r = await client.post(url, data=query)
            r.raise_for_status()
            return url, r.json() or {}
        except Exception:
            _mirror_down_until[url] = time.monotonic() + MIRROR_COOLDOWN_S
            raise

    tasks = [asyncio.create_task(one(u)) for u in live]
    err: Exception = RuntimeError("no overpass mirror")
    try:
        for fut in asyncio.as_completed(tasks):
            try:
                _, data = await fut
                return data
            except Exception as e:
                err = e
        raise err
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


NOMINATIM_URL = os.getenv("NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
GOOGLE_PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
FSQ_SEARCH_URL = "https://places-api.foursquare.com/places/search"

SEARCH_MEMORY_DAYS = int(os.getenv("SERPER_SEARCH_MEMORY_DAYS", "30"))


@to_async
def _pages_bought(vertical: str, source: str, location: str, query: str) -> int:
    """Pages of an unfinished search already paid for lately."""
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=SEARCH_MEMORY_DAYS)).isoformat()
    try:
        from app.memory.supabase_client import get_supabase
        rows = get_supabase().table("global_discovery_coverage").select("page_reached").match(
            {"vertical_key": vertical.strip().lower(), "source": source, "location_key": location.strip().lower(), "query_key": query.strip().lower()[:1000]}
        ).eq("exhausted", False).gte("last_run_at", since).limit(1).execute().data
        return int(rows[0].get("page_reached") or 0) if rows else 0
    except Exception as exc:
        logger.debug("search memory unavailable: %s", exc)
        return 0


@to_async
def _searched_recently(vertical: str, source: str, location: str, query: str) -> bool:
    """True when this exact search was run to its end lately, so its places are already saved."""
    try:
        from app.memory.supabase_client import get_supabase
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - SEARCH_MEMORY_DAYS * 86400))
        rows = get_supabase().table("global_discovery_coverage").select("id,page_reached,calls_saved").match(
            {"vertical_key": vertical.strip().lower(), "source": source, "location_key": location.strip().lower(), "query_key": query.strip().lower()[:1000]}
        ).eq("exhausted", True).gte("last_run_at", since).limit(1).execute().data
        if rows:  # the pages it would have paid for again
            get_supabase().table("global_discovery_coverage").update(
                {"calls_saved": int(rows[0].get("calls_saved") or 0) + max(1, int(rows[0].get("page_reached") or 0))}).eq("id", rows[0]["id"]).execute()
        return bool(rows)
    except Exception as exc:
        logger.debug("search memory unavailable: %s", type(exc).__name__)
        return False


async def _saved_places(vertical: str, location: str) -> list[dict]:
    """Saved leads for this trade and place: searched under these words, or in one of the city's boroughs and
    neighbourhoods, under any spelling of the trade."""
    from app.integrations.prod import area
    from app.integrations.prod.industry_terms import same_trade
    from app.integrations.prod.send_policy import _STATE_NAMES
    parts = [p.strip() for p in location.split(",") if p.strip()]
    if len(parts) > 1 and parts[-1].lower() in COUNTRY_NAMES:
        parts.pop()
    country, region, city, zone = _country_of(location), None, parts[0] if parts else None, None
    if country == "US" and parts:
        region = _STATE_NAMES.get(parts[-1].lower()) or (parts[-1].upper() if parts[-1].upper() in _STATE_NAMES.values() else None)
        city = None if region and len(parts) == 1 else parts[0]
    if city:
        zone = await area.resolve(country, region, city)

    def read() -> list[dict]:
        from app.memory.supabase_client import get_supabase
        saved = lambda: get_supabase().table("leads_global").select("*").in_("category", same_trade(vertical)).neq("business_status", "CLOSED")
        rows = saved().eq("raw_data->>searched", location.strip().lower()).limit(1000).execute().data or []
        if zone:
            # ponytail: exact city spellings as the map writes them, title-cased; matching by position needs coordinates on the row.
            near = saved().in_("city", [n.title() for n in zone.names]).limit(1000).execute().data or []
            have = {r.get("id") for r in rows}
            rows += [r for r in near if r.get("id") not in have and (not region or str(r.get("state") or region).upper() == region)]
        return rows

    try:
        rows = await asyncio.to_thread(read)
    except Exception as exc:
        logger.debug("saved places unavailable: %s", type(exc).__name__)
        return []
    return [{**r, "company_name": r.get("name"), "industry": vertical, "sources_hit": ["maps_serper"]} for r in rows]


@to_async
def _record_global_coverage(vertical: str, source: str, location: str, query: str, *, page_reached: int, raw_found: int, unique_new: int, exhausted: bool, error: str | None = None, calls: int = 0) -> None:
    """Persist source/geo/query frontier globally so later tenants reuse coverage."""
    try:
        from app.memory.supabase_client import get_supabase
        sb = get_supabase()
        key = {"vertical_key": (vertical or "").strip().lower(), "source": source, "location_key": (location or "").strip().lower(), "query_key": (query or "").strip().lower()[:1000]}
        existing = sb.table("global_discovery_coverage").select("id,runs,raw_found,unique_new_found,page_reached,exhausted,calls").match(key).limit(1).execute().data or []
        payload = {**key, "page_reached": max(page_reached, int(existing[0].get("page_reached") or 0)) if existing else page_reached, "raw_found": (int(existing[0].get("raw_found") or 0)+raw_found) if existing else raw_found, "unique_new_found": (int(existing[0].get("unique_new_found") or 0)+unique_new) if existing else unique_new, "runs": (int(existing[0].get("runs") or 0)+1) if existing else 1, "exhausted": bool(exhausted), "exhausted_at": __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat() if exhausted else None, "last_run_at": __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(), "last_error": error}
        if calls:
            payload["calls"] = (int(existing[0].get("calls") or 0) if existing else 0) + calls
        if existing: sb.table("global_discovery_coverage").update(payload).eq("id", existing[0]["id"]).execute()
        else: sb.table("global_discovery_coverage").insert(payload).execute()
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)

async def _public_city_expansion(location: str) -> list[str]:
    """Enumerate public OSM place names inside a coarse geography. Free source; best-effort."""
    loc=(location or "").strip()
    try:
        from app.integrations.prod.geo_grids import STATE_ALIASES
        if loc.lower() not in STATE_ALIASES: return []
    except Exception: return []
    bbox=await _geocode(loc)
    if not bbox: return []
    south,west,north,east=bbox
    q=f'[out:json][timeout:120];(node["place"~"^(city|town|village|municipality)$"]["name"]({south},{west},{north},{east});way["place"~"^(city|town|village|municipality)$"]["name"]({south},{west},{north},{east}););out center tags;'
    try:
        async with egress.client(timeout=140, headers=HTTP_HEADERS) as client:
            els=(await _overpass_post(client,q)).get("elements") or []
        names=[]; seen=set()
        for el in els:
            name=((el.get("tags") or {}).get("name") or "").strip()
            if name and name.lower() not in seen: seen.add(name.lower()); names.append(name)
        return names[:int(os.getenv("CITY_EXPANSION_MAX","2500"))]
    except Exception as e:
        logger.debug("public city expansion failed for %s: %s",loc,e); return []


def _safe_name(raw: dict) -> str:
    return (raw.get("title") or raw.get("name") or raw.get("display_name") or "").strip()


COUNTRY_NAMES = {"india": "IN", "united kingdom": "GB", "uk": "GB", "england": "GB", "canada": "CA", "australia": "AU",
                 "new zealand": "NZ", "ireland": "IE", "germany": "DE", "france": "FR", "united arab emirates": "AE", "uae": "AE",
                 "singapore": "SG", "usa": "US", "united states": "US"}


def _country_of(location: str) -> str:
    """The country named at the end of a location ("Pune, India"); US when none is named."""
    return COUNTRY_NAMES.get((location or "").rsplit(",", 1)[-1].strip().lower(), "US")


def _city_state(address: str, location: str) -> tuple[Optional[str], Optional[str]]:
    """City and state as the address says them. The searched place is only the fallback for the city."""
    parts = [p.strip() for p in (address or "").split(",") if p.strip()]
    if parts and parts[-1].lower() in COUNTRY_NAMES:
        parts.pop()
    if len(parts) >= 2:
        m = re.fullmatch(r"([A-Z]{2})(?: \d{5}(?:-\d{4})?)?", parts[-1]) or re.fullmatch(r"(\D+?) \d{6}", parts[-1])
        if m:
            return parts[-2], m.group(1)
    return (location.split(",")[0].strip() if location else None), None


def _normalize(raw: dict, industry: str, location: str, source: str, country: Optional[str] = None) -> Optional[dict]:
    name = _safe_name(raw)
    if len(name) < 2:
        return None
    phone = raw.get("phoneNumber") or raw.get("phone") or raw.get("tel") or ""
    website = (raw.get("website") or raw.get("websiteUri") or "").strip()
    if website and not website.startswith("http"):
        website = "https://" + website
    address = raw.get("address") or raw.get("formattedAddress") or raw.get("display_name") or ""
    place_id = raw.get("placeId") or raw.get("id") or raw.get("fsq_place_id")
    country = country or _country_of(location)
    if phone and country != "US":  # a number without + belongs to its own country
        parsed, lib = _parse_phone(phone, country)
        if parsed is not None:
            phone = lib.format_number(parsed, lib.PhoneNumberFormat.E164)
    city, state = _city_state(address, location)
    status = raw.get("businessStatus") or raw.get("status")
    fp = fingerprint(name, phone, website)
    lead = annotate_route_result({
        "name": name[:200],
        "company_name": name[:200],
        "phone": phone or None,
        "phone_normalized": normalize_phone(phone),
        "phone_e164": to_e164(phone),
        "address": address[:500] if address else None,
        "city": city,
        "state": state,
        "website": website or None,
        "website_domain": extract_domain(website) if website else None,
        "category": industry,
        "industry": industry,
        "business_status": str(status).upper() if status else None,  # not reported is not "open"
        "google_rating": raw.get("rating"),
        "review_count": raw.get("ratingCount") or raw.get("reviews") or 0,
        "google_place_id": place_id if source.startswith("google") or source == "maps" else None,
        "source": source,
        "discovery_quality": 80 if (website or phone) else 60,
        "fingerprint": fp,
        "sources_hit": [source],
        "source_ids": {source: str(place_id)} if place_id else {},
        "raw_data": {**raw, "searched": (location or "").strip().lower()},
    }, route_cell={"source": source, "source_family": source, "sub_icp_id": industry,
                   "geography": location, "query": industry, "result_budget": 1},
       raw=raw, requested_limit=1, cursor={"page": 1, "token": None}, page=1,
       evidence_level="L1", billable=source not in {"osm", "osm_nominatim"})
    from app.integrations.prod import contact_candidates as cc
    from app.integrations.prod.enricher import _email_belongs
    cc.add(lead, "phone", phone, source, 0.5)
    email = raw.get("email")
    if email and "@" in str(email):
        email = str(email).split(";")[0].strip()
        cc.add(lead, "email", email, source, 0.5, identity=_email_belongs(email.lower(), lead["website_domain"], name))
    return lead


def _dedupe(items: list[dict]) -> list[dict]:
    return stable_route_dedupe(items)


DIRECTORY_DOMAINS = (
    "yelp.com", "yellowpages.com", "bbb.org", "manta.com", "superpages.com",
    "mapquest.com", "chamberofcommerce.com", "foursquare.com", "tripadvisor.com",
    "alignable.com", "mapquest.com", "angi.com", "thumbtack.com",
)
SOCIAL_DOMAINS = (
    "linkedin.com/company", "linkedin.com/in", "instagram.com", "facebook.com",
)


def _discovery_query_matrix(industry: str, location: str, queries: list[str]) -> list[str]:
    """Generate independent search partitions so a search-engine result window never
    becomes the ICP ceiling. The matrix is deliberately deterministic for coverage
    tracking and repeatable runs.
    """
    loc = (location or "").strip()
    out: list[str] = []
    for base in queries or [industry]:
        b = (base or industry).strip()
        if not b:
            continue
        variants = [
            f'{b} {loc}', f'{b} near {loc}', f'{b} in {loc}',
            f'{b} {loc} official website', f'{b} {loc} business',
            f'{b} {loc} directory', f'"{b}" "{loc}"',
            f'{b} {loc} services', f'{b} {loc} locations',
            f'{b} {loc} owner', f'{b} {loc} contact',
        ]
        variants.extend(f'site:{domain} {b} {loc}' for domain in DIRECTORY_DOMAINS)
        variants.extend(f'site:{domain} {b} {loc}' for domain in SOCIAL_DOMAINS)
        out.extend(variants)
    # Preserve order and remove exact duplicates.
    return list(dict.fromkeys(x.strip() for x in out if x.strip()))


async def _serper_maps_page(key: str, query: str, location: str, page: int, num: int = 10, country: Optional[str] = None) -> list[dict]:
    """One page of Maps places (Serper gives 10 a page, so ``num`` is not sent). One retry on a server error."""
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("serper_maps")
    async with egress.client(timeout=45) as client:
        for attempt in (1, 2):
            try:
                r = await client.post(
                    SERPER_MAPS,
                    headers={"X-API-KEY": key, "Content-Type": "application/json"},
                    # The place is in the words: Serper's "location" takes only its own place names, and a guessed "gl" biases results.
                    json={"q": f"{query} {location}".strip(), "page": page, **({"gl": country.lower()} if country else {})},
                )
                r.raise_for_status()
                return (r.json() or {}).get("places") or []
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if attempt == 2 or (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500):
                    raise
                await asyncio.sleep(1.0)
    return []


async def serper_maps_exhaustive(industry: str, location: str, queries: list[str], max_pages: Optional[int] = None, *,
                                 max_calls: Optional[int] = None, country: Optional[str] = None) -> list[dict]:
    """Page through Maps for each search term until a page brings nothing new.

    Every page is a paid call: ``max_calls`` is the order's budget, ``max_pages`` (SERPER_MAX_PAGES, 50) only stops an endless list.
    """
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("serper_maps")
    out: list[dict] = []
    seen: set[str] = set()
    route_events: list[dict[str, Any]] = []
    matrix = list({q.strip().lower(): q.strip() for q in (queries or [industry]) if q and q.strip()}.values())
    configured = max_pages if max_pages is not None else int(os.getenv("SERPER_MAX_PAGES") or 50)
    calls = 0
    # A search run to its end lately is not paid for again: its places come from what was saved.
    saved = await _saved_places(industry, location)
    if saved:
        matrix = [q for q in matrix if not await _searched_recently(industry, "maps_serper", location, q)]
        for lead in saved:
            seen.add(lead.get("fingerprint")); out.append(lead)
    for q in matrix:
        if max_calls is not None and calls >= max_calls:
            break
        previous_page_keys: set[str] = set()
        stale_pages = 0
        page = 1 + await _pages_bought(industry, "maps_serper", location, q)  # a budget stops mid-search; carry on from there
        raw_found_q = 0
        unique_new_q = 0
        terminated_exhausted = False
        calls_before = calls
        while True:
            if configured > 0 and page > configured:
                terminated_exhausted = True  # as deep as searches go
                break
            if max_calls is not None and calls >= max_calls:
                break
            try:
                calls += 1
                batch = await with_key_rotation("serper", lambda key, p=page: _serper_maps_page(key, q, location, p, country=country))
            except KeyPoolExhausted as exc:
                route_events.append({"route_cell_id": route_cell_id("maps_serper", sub_icp=industry, geography=location, query=q),
                                     "typed_error": typed_route_error(exc, category="quota_exhausted", retryable=False),
                                     "page": page, "cursor": {"page": page}})
                logger.warning("Serper key pool exhausted at maps page=%s location=%s", page, location)
                break
            except Exception as e:
                route_events.append({"route_cell_id": route_cell_id("maps_serper", sub_icp=industry, geography=location, query=q),
                                     "typed_error": typed_route_error(e, fallback_reason="maps_page_failure"),
                                     "page": page, "cursor": {"page": page}})
                logger.warning("Serper maps page failed q=%s page=%s: %s", q, page, type(e).__name__)
                break
            if not batch:
                terminated_exhausted = True
                break
            raw_found_q += len(batch)
            new = 0
            page_keys: set[str] = set()
            for raw in batch:
                lead = _normalize(raw, industry, location, "maps_serper", country)
                if not lead:
                    continue
                k = lead["fingerprint"]
                page_keys.add(k)
                if k not in seen:
                    seen.add(k); out.append(lead); new += 1
            unique_new_q += new
            if page_keys and page_keys <= previous_page_keys:
                stale_pages += 1
            else:
                stale_pages = 0
            if stale_pages >= 2 or new == 0:  # pages hold 10 places, so a short page is not the end; an empty one is
                terminated_exhausted = True
                break
            previous_page_keys = page_keys
            page += 1
            await asyncio.sleep(float(os.getenv("DISCOVERY_PAGE_DELAY", "0.35")))
        await _record_global_coverage(industry, "maps_serper", location, q, page_reached=max(0,page-1), raw_found=raw_found_q, unique_new=unique_new_q, exhausted=terminated_exhausted, calls=calls - calls_before)
    return RouteBatch(out, contract={"contract_version": "leadx-route-result-v1", "source": "maps_serper",
                                      "source_family": "local", "actual_result_count": len(out),
                                      "exhausted": not route_events, "calls": calls}, route_events=route_events)


async def serper_web_exhaustive(industry: str, location: str, queries: list[str], max_pages: Optional[int] = None) -> list[dict]:
    """Federated public-web discovery.

    Search-engine windows are partitioned by business terminology, directories and
    social domains. We continue until empty/repeated pages, not after a fixed lead
    count. Results remain public-web evidence; no private-account bypass is used.
    """
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("serper_search")
    out: list[dict] = []
    seen: set[str] = set()
    route_events: list[dict[str, Any]] = []
    matrix = _discovery_query_matrix(industry, location, queries)
    configured = max_pages if max_pages is not None else int(os.getenv("SERPER_WEB_MAX_PAGES", "0"))
    for q in matrix:
        previous: set[str] = set()
        stale_pages = 0
        page = 1
        raw_found_q = 0
        unique_new_q = 0
        terminated_exhausted = False
        while True:
            if configured > 0 and page > configured:
                break
            try:
                async def _call(key: str) -> list[dict]:
                    async with egress.client(timeout=35) as client:
                        r = await client.post(
                            SERPER_SEARCH,
                            headers={"X-API-KEY": key, "Content-Type": "application/json"},
                            json={"q": q, "num": 10, "page": page},
                        )
                        r.raise_for_status()
                        return (r.json() or {}).get("organic") or []
                batch = await with_key_rotation("serper", _call)
            except KeyPoolExhausted as exc:
                route_events.append({"route_cell_id": route_cell_id("web_serper", sub_icp=industry, geography=location, query=q),
                                     "typed_error": typed_route_error(exc, category="quota_exhausted", retryable=False),
                                     "page": page, "cursor": {"page": page}})
                logger.warning("Serper key pool exhausted for web query=%s", q)
                break
            except Exception as e:
                route_events.append({"route_cell_id": route_cell_id("web_serper", sub_icp=industry, geography=location, query=q),
                                     "typed_error": typed_route_error(e, fallback_reason="web_page_failure"),
                                     "page": page, "cursor": {"page": page}})
                logger.debug("Serper web exhausted/failed q=%s page=%s: %s", q, page, type(e).__name__)
                break
            if not batch:
                terminated_exhausted = True
                break
            raw_found_q += len(batch)
            current: set[str] = set()
            for item in batch:
                link = (item.get("link") or "").split("?")[0].rstrip("/")
                if not link.startswith("http"):
                    continue
                title = (item.get("title") or "").strip()
                snippet = (item.get("snippet") or "").strip()
                name = re.split(r"\s+[|•-]\s+", title)[0].strip()
                if len(name) < 2:
                    continue
                # Avoid pure encyclopedia/job noise; directory/social hits are useful.
                if re.search(r"\b(jobs?|careers?|salary|wikipedia|course|coupon)\b", f"{title} {snippet}", re.I):
                    continue
                lead = _normalize({"name": name, "website": link, "address": location}, industry, location, "web_serper")
                if not lead:
                    continue
                lead["snippet"] = snippet[:1000]
                lead["source_query"] = q[:500]
                host = re.sub(r"^www\.", "", re.split(r"/", link.split("://", 1)[-1])[0].lower())
                if any(d in host for d in DIRECTORY_DOMAINS):
                    lead["directory_source"] = host
                if any(d in host for d in SOCIAL_DOMAINS):
                    lead["social_discovery_source"] = host
                current.add(lead["fingerprint"])
                if lead["fingerprint"] not in seen:
                    seen.add(lead["fingerprint"]); out.append(lead); unique_new_q += 1
            if current and current <= previous:
                stale_pages += 1
            else:
                stale_pages = 0
            if stale_pages >= 2 or len(batch) < 10:
                terminated_exhausted = True
                break
            previous = current
            page += 1
        await _record_global_coverage(industry, "web_serper", location, q, page_reached=max(0,page-1), raw_found=raw_found_q, unique_new=unique_new_q, exhausted=terminated_exhausted)
    return RouteBatch(out, contract={"contract_version": "leadx-route-result-v1", "source": "web_serper",
                                      "source_family": "public_web", "actual_result_count": len(out),
                                      "exhausted": not route_events}, route_events=route_events)


_GEOCODE_CACHE: dict[str, Optional[tuple[float, float, float, float]]] = {}  # Nominatim allows ~1 request/s; a place's bbox does not change


async def _geocode(location: str) -> Optional[tuple[float, float, float, float]]:
    key = (location or "").strip().lower()
    if key in _GEOCODE_CACHE:
        return _GEOCODE_CACHE[key]
    box = await _geocode_uncached(location)
    if box:
        _GEOCODE_CACHE[key] = box
    return box


async def _geocode_uncached(location: str) -> Optional[tuple[float, float, float, float]]:
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("maps")
    try:
        headers = HTTP_HEADERS
        async with egress.client(timeout=20, headers=headers) as client:
            r = await client.get(NOMINATIM_URL, params={"q": location, "format": "json", "limit": 1})
            r.raise_for_status()
            rows = r.json() or []
            if not rows:
                return None
            x = rows[0]
            bb = x.get("boundingbox")
            if not bb or len(bb) != 4:
                return None
            south, north, west, east = map(float, (bb[0], bb[1], bb[2], bb[3]))
            return south, west, north, east
    except Exception as e:
        logger.debug("geocode failed %s: %s", location, e)
        return None


def _grid_bbox(bbox: tuple[float, float, float, float], max_cells: int = 512) -> list[tuple[float, float, float, float]]:
    south, west, north, east = bbox
    lat_span = max(0.01, north - south)
    lon_span = max(0.01, east - west)
    cells = max(1, min(max_cells, math.ceil(math.sqrt((lat_span * lon_span) / 0.03))))
    rows = cols = max(1, cells)
    while rows * cols > max_cells:
        cols -= 1
    out = []
    for r in range(rows):
        for c in range(cols):
            s = south + lat_span * r / rows
            n = south + lat_span * (r + 1) / rows
            w = west + lon_span * c / cols
            e = west + lon_span * (c + 1) / cols
            out.append((s, w, n, e))
    return out


OSM_TAGS = {
    "dental": [("amenity", "dentist"), ("healthcare", "dentist")],
    "medspa": [("healthcare", "clinic"), ("amenity", "clinic"), ("shop", "beauty")],
    "salon": [("shop", "hairdresser"), ("shop", "beauty")],
    "gym": [("leisure", "fitness_centre"), ("leisure", "sports_centre")],
    "plumbing": [("craft", "plumber")],
    "hvac": [("craft", "hvac")],
    "lawyer": [("office", "lawyer")],
    "roofing": [("craft", "roofer")],
}


async def osm_exhaustive(industry: str, location: str) -> list[dict]:
    """Collect named OSM businesses, using Nominatim when Overpass is unavailable."""
    bbox = await _geocode(location)
    if not bbox:
        from app.integrations.prod.osm_fallback import discover_osm_businesses
        return await discover_osm_businesses(industry, location, limit=int(os.getenv("OSM_NOMINATIM_LIMIT", "50")))
    from app.integrations.prod.industry_terms import canonical
    word = canonical(industry)
    word = {"plumber": "plumbing", "roofer": "roofing", "dentist": "dental"}.get(word, word)
    tags = OSM_TAGS.get(word.replace(" ", ""), [])
    if not tags:
        tags = [("shop", "*"), ("office", "*"), ("amenity", "*")]
    out: list[dict] = []
    seen: set[str] = set()
    failure_count = 0
    max_failures = max(1, min(int(os.getenv("OSM_MAX_CONSECUTIVE_FAILURES", "1")), 20))
    for south, west, north, east in _grid_bbox(bbox, max_cells=int(os.getenv("OSM_MAX_CELLS", "512"))):
        clauses = []
        for key, value in tags:
            if value == "*":
                clauses.append(f'node["{key}"]["name"]({south},{west},{north},{east});')
                clauses.append(f'way["{key}"]["name"]({south},{west},{north},{east});')
            else:
                clauses.append(f'node["{key}"="{value}"]["name"]({south},{west},{north},{east});')
                clauses.append(f'way["{key}"="{value}"]["name"]({south},{west},{north},{east});')
        query = "[out:json][timeout:30];(" + "".join(clauses) + ");out center tags;"
        try:
            async with egress.client(timeout=float(os.getenv("OSM_REQUEST_TIMEOUT", "35")), headers=HTTP_HEADERS) as client:
                elements = (await _overpass_post(client, query)).get("elements") or []
        except Exception as e:
            failure_count += 1
            logger.warning("Overpass cell failed %s: %s", location, e)
            if failure_count >= max_failures:
                logger.warning("Overpass disabled for location=%s after %s consecutive failures; continuing with Nominatim OSM fallback", location, failure_count)
                from app.integrations.prod.osm_fallback import discover_osm_businesses
                return await discover_osm_businesses(industry, location, limit=int(os.getenv("OSM_NOMINATIM_LIMIT", "50")))
            continue
        failure_count = 0
        for el in elements:
            tags_data = el.get("tags") or {}
            name = tags_data.get("name")
            if not name:
                continue
            addr = " ".join(x for x in [tags_data.get("addr:housenumber"), tags_data.get("addr:street"), tags_data.get("addr:city"), tags_data.get("addr:state"), tags_data.get("addr:postcode")] if x)
            raw = {"name": name, "phone": tags_data.get("phone") or tags_data.get("contact:phone"), "website": tags_data.get("website") or tags_data.get("contact:website"), "email": tags_data.get("email") or tags_data.get("contact:email"), "address": addr, "id": f"osm:{el.get('type')}:{el.get('id')}"}
            lead = _normalize(raw, industry, location, "osm")
            if lead and lead["fingerprint"] not in seen:
                seen.add(lead["fingerprint"]); out.append(lead)
    return out


async def google_places_exhaustive(industry: str, location: str, queries: list[str], max_pages: int = 50) -> list[dict]:
    """Optional direct Places API adapter. Uses page tokens plus query families."""
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("google_places")
    api_key = os.getenv("GOOGLE_MAPS_API_KEY") or os.getenv("GOOGLE_PLACES_API_KEY")
    if not api_key:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    headers = {"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": "places.id,places.displayName,places.formattedAddress,places.websiteUri,places.nationalPhoneNumber,places.rating,places.userRatingCount,businessStatus,nextPageToken"}
    for q in queries:
        token = None
        for _ in range(max_pages):
            body: dict[str, Any] = {"textQuery": f"{q} {location}", "pageSize": 20}
            if token:
                body["pageToken"] = token
            try:
                async with egress.client(timeout=35) as client:
                    r = await client.post(GOOGLE_PLACES_URL, headers=headers, json=body)
                    r.raise_for_status(); data = r.json() or {}
            except Exception as e:
                logger.warning("Google Places failed q=%s: %s", q, e); break
            places = data.get("places") or []
            if not places:
                break
            for p in places:
                lead = _normalize({
                    "id": p.get("id"), "name": (p.get("displayName") or {}).get("text"),
                    "address": p.get("formattedAddress"), "websiteUri": p.get("websiteUri"),
                    "phone": p.get("nationalPhoneNumber"), "rating": p.get("rating"),
                    "ratingCount": p.get("userRatingCount"), "businessStatus": p.get("businessStatus"),
                }, industry, location, "google_places")
                if lead and lead["fingerprint"] not in seen:
                    seen.add(lead["fingerprint"]); out.append(lead)
            token = data.get("nextPageToken")
            if not token:
                break
            await asyncio.sleep(0.2)
    return out


async def foursquare_exhaustive(industry: str, location: str, queries: list[str], max_cells: int = 512) -> list[dict]:
    """Optional FSQ adapter. Geographic tiling avoids relying on a small page window."""
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("foursquare")
    api_key = os.getenv("FOURSQUARE_API_KEY") or os.getenv("FSQ_API_KEY")
    if not api_key:
        return []
    bbox = await _geocode(location)
    if not bbox:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for cell in _grid_bbox(bbox, max_cells=max_cells):
        south, west, north, east = cell
        lat = (south + north) / 2; lon = (west + east) / 2
        radius = int(min(100000, max(500, math.hypot((north-south)*111000, (east-west)*111000) / 2)))
        for q in queries:
            try:
                async with egress.client(timeout=35) as client:
                    r = await client.get(FSQ_SEARCH_URL, headers={"Authorization": f"Bearer {api_key}", "X-Places-Api-Version": "2025-06-17"}, params={"ll": f"{lat},{lon}", "radius": radius, "query": q, "limit": 50, "fields": "fsq_place_id,name,location,tel,website,rating,stats"})
                    r.raise_for_status(); rows = (r.json() or {}).get("results") or []
            except Exception as e:
                logger.debug("FSQ failed %s: %s", q, e); continue
            for p in rows:
                loc = p.get("location") or {}
                addr = ", ".join(x for x in [loc.get("address"), loc.get("locality"), loc.get("region"), loc.get("postcode")] if x)
                lead = _normalize({"id": p.get("fsq_place_id"), "name": p.get("name"), "address": addr, "phone": p.get("tel"), "website": p.get("website"), "rating": p.get("rating"), "reviews": (p.get("stats") or {}).get("total_ratings")}, industry, location, "foursquare")
                if lead and lead["fingerprint"] not in seen:
                    seen.add(lead["fingerprint"]); out.append(lead)
    return out


async def discover_exhaustive(
    industry: str,
    locations: list[str],
    queries: list[str],
    sources: Optional[dict[str, bool]] = None,
) -> list[dict]:
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("lead_generation")
    # Free/public sources are the default. Paid-provider adapters are opt-in
    # only when explicitly enabled in runtime configuration.
    enabled = {
        "maps": True, "google_places": bool(os.getenv("GOOGLE_PLACES_API_KEY")) or os.getenv("ENABLE_GOOGLE_PLACES", "0") == "1",
        "osm": True, "foursquare": bool(os.getenv("FOURSQUARE_API_KEY") or os.getenv("FSQ_API_KEY")) or os.getenv("ENABLE_FOURSQUARE", "0") == "1",
        "web": True, "linkedin": True, "instagram": True, "yelp": True, "facebook": True,
    }
    enabled.update(sources or {})
    expanded = list(locations)
    # State-level inputs are expanded using free OSM geography so every city/town
    # is searched, not only a curated list of major metros.
    for loc in list(locations):
        for city in await _public_city_expansion(loc):
            expanded.append(f"{city}, {loc}")
    locations = list(dict.fromkeys(expanded))
    batches: list[list[dict]] = []
    route_events: list[dict[str, Any]] = []
    for location in locations:
        tasks = []
        if enabled.get("maps"):
            tasks.append(serper_maps_exhaustive(industry, location, queries, None))
        if enabled.get("google_places"):
            tasks.append(google_places_exhaustive(industry, location, queries))
        if enabled.get("osm"):
            tasks.append(osm_exhaustive(industry, location))
        if enabled.get("foursquare"):
            tasks.append(foursquare_exhaustive(industry, location, queries))
        # Social/directories are separate discovery lanes. The previous
        # implementation set these flags but never executed them in exhaustive
        # mode, which made "all sources" effectively Maps + Web. Keep them in a
        # dedicated multi-source task so LinkedIn/Instagram/Yelp/Facebook each
        # actually run and remain identifiable in sources_hit.
        social_enabled = {
            "maps": False,
            "linkedin": bool(enabled.get("linkedin")),
            "instagram": bool(enabled.get("instagram")),
            "web": bool(enabled.get("web")),
            "yelp": bool(enabled.get("yelp")),
            "facebook": bool(enabled.get("facebook")),
        }
        if any(social_enabled.values()):
            from app.integrations.prod.multi_source_discovery import discover_multi_source
            tasks.append(discover_multi_source(
                industry=industry,
                locations=[location],
                queries=queries,
                sources=social_enabled,
                budget={
                    "maps": 0, "linkedin": 25, "instagram": 20, "web": 30,
                    "yelp": 20, "facebook": 20,
                },
                min_quality=0,
            ))
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            labels = []
            if enabled.get("maps"): labels.append("maps_serper")
            if enabled.get("google_places"): labels.append("google_places")
            if enabled.get("osm"): labels.append("osm")
            if enabled.get("foursquare"): labels.append("foursquare")
            if any(social_enabled.values()): labels.append("multi_source_social_web")
            for source_name, result in zip(labels, results):
                if isinstance(result, Exception):
                    logger.warning("exhaustive source failed source=%s: %s", source_name, result)
                else:
                    route_events.extend(list(getattr(result, "route_events", []) or []))
                    await _record_global_coverage(industry, source_name, location, "*", page_reached=0, raw_found=len(result or []), unique_new=len(result or []), exhausted=not bool(getattr(result, "route_events", [])))
                    if result:
                        batches.append(result)
    # Use existing high-quality merge/entity resolution logic.
    from app.integrations.prod.multi_source_discovery import merge_leads
    merged = merge_leads(batches, min_quality=0)
    try:
        from app.integrations.prod.entity_resolution import resolve_entities
        merged = resolve_entities(merged)
    except Exception as e:
        logger.warning("entity resolution skipped: %s", e)
    try:
        from app.integrations.prod.source_lanes import annotate_lane
        for lead in merged:
            annotate_lane(lead)
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
    logger.info("EXHAUSTIVE discovery industry=%s locations=%s raw_batches=%s merged=%s", industry, len(locations), sum(map(len, batches)), len(merged))
    return RouteBatch(merged, contract={"contract_version": "leadx-route-result-v1", "source": "exhaustive",
                                      "source_family": "mixed", "actual_result_count": len(merged),
                                      "exhausted": not route_events}, route_events=route_events)
