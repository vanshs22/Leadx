"""Every discovery route in one place, used by every order path: the free sources, then every search lane, then paid connectors.

A lane is one site searched one way. The 1,000 lanes of ``intensive_discovery`` and the web sites of ``discovery_catalog``
share searches, so each search is run once. What a search found is remembered per industry and town for 30 days
(``global_discovery_coverage``), which is also where the next batch starts and where the route report comes from.

Env: LEADX_SEARCH_LANES=0 turns the search lanes off. LEADX_SEARCH_MONTHLY_LIMIT caps searches per month (0 = no cap).
LEADX_SEARCH_BATCH (40) searches per step. LEADX_LIST_PAGES (10) list pages read per step, only where robots.txt allows.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Optional
from urllib.parse import urlsplit

from app.integrations.prod.discovery_catalog import DISCOVERY_LANES, DISCOVERY_SOURCES
from app.integrations.prod.exhaustive_discovery import COUNTRY_NAMES, _record_global_coverage
from app.integrations.prod.intensive_discovery import SOURCE_LANES
from app.integrations.prod.key_pool import has_key
from app.integrations.prod.paid_policy import paid_fallback_mode
from app.integrations.prod.web_search import norm_url, searxng_search, searxng_url, serper_search

logger = logging.getLogger("lead_engine.routes")

FREE_ROUTES = ("nppes", "city_records", "companies_house", "directories", "osm")  # open data is paged by the order itself
_SOCIAL = {"facebook.com", "instagram.com", "linkedin.com", "x.com", "threads.net", "tiktok.com", "youtube.com", "pinterest.com"}
_PHONE = re.compile(r"(?<![\w/.])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,5}\)|\d{2,5})(?:[\s.-]?\d{2,4}){2,3}(?![\w/])")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LIST_TITLE = re.compile(r"^(?:the\s+)?(?:top|best|find|compare)\b|\b\d{1,3}\+?\s+(?:best|top)\b|\b(?:best|top)\s+\d{1,3}\b"
                         r"|\bnear\s+(?:me|you)\b|\bjobs?\b|\bhiring\b|\bsalar(?:y|ies)\b|\bdirectory\b|\blist of\b", re.I)
_TITLE_END = re.compile(r"\s+[|–—·•-]\s+|\s*\|\s*|\s+\(@|\s*[:·]\s+(?=reviews?\b)|,?\s+reviews?\b", re.I)


@lru_cache(maxsize=1)
def lanes_by_search() -> dict[tuple[str, str], list[str]]:
    """(site, search template) -> the lanes that search covers. Lane order is kept, so directories are searched first."""
    out: dict[tuple[str, str], list[str]] = {}
    for lane in SOURCE_LANES:
        out.setdefault((lane.domain, lane.query_template), []).append(lane.name)
    catalog: dict[str, list[str]] = {}
    for lane in DISCOVERY_LANES:
        catalog.setdefault(lane["source"], []).append(lane["lane_id"])
    for source in DISCOVERY_SOURCES:
        if source.mode == "web_domain" and source.domain:
            out.setdefault((source.domain, 'site:{domain} "{industry}" "{location}"'), []).extend(catalog.get(source.name, []))
    return out


_SWEEP = ('"{industry}" "{location}"', 'site:yelp.com "{industry}" "{location}"', 'site:facebook.com "{industry}" "{location}"',
          'site:instagram.com "{industry}" "{location}"', 'site:linkedin.com/company "{industry}" "{location}"')


def place(country: str, region: Optional[str], city: Optional[str]) -> str:
    name = next((n.title() for n, code in COUNTRY_NAMES.items() if code == country), country)
    region = str(region or "").removeprefix(country + "-")
    if city and region:
        return f"{city}, {region}"
    return f"{city or region}, {name}" if city or region else name


def _phone_in(text: str, country: str) -> Optional[str]:
    for found in _PHONE.findall(text):
        digits = re.sub(r"\D", "", found)
        if country in {"US", "CA"}:
            ok = len(digits) == 10 or (len(digits) == 11 and digits[0] == "1")
        elif country == "GB":
            ok = (digits.startswith("0") and len(digits) in (10, 11)) or (digits.startswith("44") and len(digits) in (11, 12, 13))
        else:
            ok = 9 <= len(digits) <= 13
        if ok:
            return found.strip()
    return None


def is_list_page(title: str, industry: str) -> bool:
    word = re.escape(industry.strip().lower().rstrip("s"))
    return bool(_LIST_TITLE.search(title) or re.search(rf"\b{word}s\s+(?:in|near)\b", title, re.I))


def _names_town(result: dict, city: Optional[str]) -> bool:
    """Engines drift to other places, so a page is used for a town only when it names that town."""
    link = str(result.get("link") or "").replace("-", " ").replace("+", " ").replace("%20", " ")
    return not city or city.lower() in f"{result.get('title') or ''} {result.get('snippet') or ''} {link}".lower()


def business(result: dict, industry: str, country: str, region: Optional[str], city: Optional[str]) -> Optional[dict]:
    """One search result as one business, or None. A result counts only when it names one business, shows a phone or an
    email, and mentions the town asked for: a page title alone is not a lead."""
    link, title = str(result.get("link") or ""), str(result.get("title") or "")
    if not link.startswith("http") or not title or is_list_page(title, industry):
        return None
    text = f"{title} {result.get('snippet') or ''}"
    if not _names_town(result, city):
        return None
    phone, email = _phone_in(text, country), _EMAIL.search(text)
    if not phone and not email:
        return None
    name = _TITLE_END.split(title)[0].strip(" .-|")
    if len(name) < 3 or name.lower().rstrip("s") == industry.strip().lower().rstrip("s"):
        return None
    domain = urlsplit(link).netloc.lower().removeprefix("www.")
    social = any(domain == d or domain.endswith("." + d) for d in _SOCIAL)
    return {"id": norm_url(link)[:300], "source": f"search:{domain}", "name": name, "phone": phone, "email": email.group(0) if email else None,
            "website": None, "city": city, "region": region, "source_url": link, "socials": [link] if social else []}


def drop_shared_phones(rows: list[dict]) -> list[dict]:
    """A number shown under three different names is the directory's own, not a business's."""
    names: dict[str, set] = {}
    for r in rows:
        if r.get("phone"):
            names.setdefault(re.sub(r"\D", "", r["phone"]), set()).add(r["name"].lower())
    return [r for r in rows if not r.get("phone") or len(names[re.sub(r"\D", "", r["phone"])]) < 3]


def _all(query) -> list[dict]:
    """Every row of a query. Supabase answers at most 1,000 at a time, and one town has more searches than that."""
    rows: list[dict] = []
    for page in range(200):
        got = query().order("id").range(page * 1000, page * 1000 + 999).execute().data or []
        rows += got
        if len(got) < 1000:
            break
    return rows


def _pages_read(industry: str, location: str) -> dict[str, int]:
    """Searches read part of the way: the last page reached."""
    from app.memory.supabase_client import get_supabase
    rows = _all(lambda: get_supabase().table("global_discovery_coverage").select("query_key,page_reached,exhausted").match(
        {"vertical_key": industry.strip().lower(), "source": "lane_search", "location_key": location.strip().lower()}))
    return {r["query_key"]: int(r.get("page_reached") or 0) for r in rows if not r.get("exhausted")}


def _done_searches(industry: str, location: str, source: str) -> set[str]:
    from app.memory.supabase_client import get_supabase
    since = (datetime.now(timezone.utc) - timedelta(days=int(os.getenv("SERPER_SEARCH_MEMORY_DAYS", "30")))).isoformat()
    return {r["query_key"] for r in _all(lambda: get_supabase().table("global_discovery_coverage").select("query_key").match(
        {"vertical_key": industry.strip().lower(), "source": source, "location_key": location.strip().lower()}
    ).eq("exhausted", True).gte("last_run_at", since))}


CLAIMED = "claimed"  # last_error of a search that is running now


def _key(query: str) -> str:
    return query.strip().lower()[:1000]


def _used_this_month() -> int:
    from app.memory.supabase_client import get_supabase
    start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
    return sum(int(r.get("calls") or 0) for r in _all(lambda: get_supabase().table("global_discovery_coverage").select("calls")
                                                      .eq("source", "lane_search").gte("last_run_at", start)))


def _claim_searches(industry: str, location: str, todo: list[str], size: int, limit: int) -> list[str]:
    """Reserve up to ``size`` searches before they run, so two orders never pay for the same one or pass the monthly limit together.
    A claim is a memory row that is not done yet. One left by a crashed job can be taken again after an hour."""
    from app.memory.supabase_client import get_supabase
    sb, now = get_supabase(), datetime.now(timezone.utc)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    place_key = {"vertical_key": industry.strip().lower(), "source": "lane_search", "location_key": location.strip().lower()}
    rows = {r["query_key"]: r for r in _all(lambda: sb.table("global_discovery_coverage").select("id,query_key,last_run_at,last_error,exhausted,calls,page_reached").match(place_key))}

    def ran(row: dict) -> datetime:
        return datetime.fromisoformat(row["last_run_at"].replace("Z", "+00:00"))

    def stuck(q: str) -> bool:  # refused part of the way last time: the others go first
        row = rows.get(_key(q)) or {}
        return bool(row.get("page_reached") and row.get("last_error"))

    free = sorted((q for q in todo if not ((row := rows.get(_key(q))) and row.get("last_error") == CLAIMED and ran(row) > now - timedelta(hours=1))),
                  key=stuck)[:size]
    claim = {"exhausted": False, "last_error": CLAIMED, "last_run_at": now.isoformat()}
    new = [{**place_key, "query_key": _key(q), **claim, "calls": 1} for q in free if _key(q) not in rows]
    won = {r["query_key"] for r in sb.table("global_discovery_coverage").upsert(
        new, on_conflict="vertical_key,source,location_key,query_key", ignore_duplicates=True).execute().data or []} if new else set()
    for row in (rows[_key(q)] for q in free if _key(q) in rows):
        calls = (int(row.get("calls") or 0) if ran(row) >= month else 0) + 1
        # A search finished or left long ago starts again at page one.
        old = row.get("exhausted") or ran(row) < now - timedelta(days=int(os.getenv("SERPER_SEARCH_MEMORY_DAYS", "30")))
        # Only if nobody took it since it was read.
        if sb.table("global_discovery_coverage").update({**claim, "calls": calls, **({"page_reached": 0} if old else {})}).eq("id", row["id"]).eq("last_run_at", row["last_run_at"]).execute().data:
            won.add(row["query_key"])
    batch = [q for q in free if _key(q) in won]
    if limit and batch:  # counted after claiming, so every other order's claims are in the count
        over = min(len(batch), max(0, _used_this_month() - limit))
        if over:
            logger.warning("search limit of %s a month reached", limit)
            _release_searches(industry, location, batch[len(batch) - over:], None)
            batch = batch[:len(batch) - over]
    return batch


def _release_searches(industry: str, location: str, queries: list[str], error: Optional[str]) -> None:
    """Give back claims whose search did not run or failed: not counted, not done."""
    from app.memory.supabase_client import get_supabase
    table = "global_discovery_coverage"
    for q in queries:
        key = {"vertical_key": industry.strip().lower(), "source": "lane_search", "location_key": location.strip().lower(), "query_key": _key(q)}
        for row in get_supabase().table(table).select("id,calls").match(key).execute().data or []:
            get_supabase().table(table).update({"calls": max(0, int(row.get("calls") or 0) - 1), "last_error": error}).eq("id", row["id"]).execute()


async def search_ready() -> bool:
    """A search service: SearXNG, or a Serper key from the environment or the admin key pool.
    LEADX_PAID_FALLBACK=never and LEADX_SEARCH_PAID_FALLBACK=0 leave only SearXNG."""
    if os.getenv("LEADX_SEARCH_LANES", "1") == "0":
        return False
    return bool(searxng_url()) or (_paid_search_on() and await has_key("serper"))


def _paid_search_on() -> bool:
    return paid_fallback_mode() != "never" and os.getenv("LEADX_SEARCH_PAID_FALLBACK", "1") != "0"


def _last_page() -> int:
    """How deep one search may go. A paid page costs a credit, so it has its own, lower limit."""
    if searxng_url():
        return int(os.getenv("LEADX_SEARCH_MAX_PAGES", "50"))
    return int(os.getenv("LEADX_LANE_PAID_PAGES", "10"))


async def _search(query: str, paid: bool = True, start: int = 1) -> list[dict]:
    """The next few pages of one search, from ``start``. Raises when the service fails on the first of them,
    so a failed search is never remembered as an empty one."""
    pages = int(os.getenv("LEADX_SEARCH_PAGES_PER_RUN", "5"))
    if searxng_url():
        fallback = paid and _paid_search_on()
        try:
            rows = await searxng_search(query, pages, strict=True, start_page=start)
        except Exception:
            if not fallback or not await has_key("serper"):
                raise
        else:
            # An empty later page is the end of the list, not a reason to pay.
            if rows or start > 1 or not fallback or not await has_key("serper"):
                return rows
    paid_left = int(os.getenv("LEADX_LANE_PAID_PAGES", "10")) - start + 1
    if paid_left < 1:
        return []
    return await serper_search(query, min(pages, paid_left), strict=True, start_page=start)


async def _find_websites(rows: list[dict]) -> None:
    """A business found on a directory or social page usually has a site of its own: it is what enrichment reads."""
    from app.integrations.prod.geonix_client import live_calls_allowed
    from app.integrations.prod.website_finder import find_website
    if not live_calls_allowed():
        return
    # shortcut: a batch looks up this many, to keep it quick and light on proxy traffic. Raise it if many leads stay without a site.
    todo = [r for r in rows if not r.get("website")][:int(os.getenv("LEADX_FIND_SITES", "20"))]
    found = await asyncio.gather(*(find_website(r["name"], r.get("city") or "", r.get("phone") or "") for r in todo), return_exceptions=True)
    for row, got in zip(todo, found):
        if isinstance(got, dict):
            row["website"] = got["website"]


async def search_lanes(industry: str, country: str, region: Optional[str], city: Optional[str], *, paid: bool = True,
                       progress: Optional[dict] = None) -> tuple[list[dict], bool]:
    """The next batch of searches not run lately for this industry and place. Returns (businesses, more searches left).
    ``progress`` is told how many towns and postcodes are searched one by one, and how many are still to do."""
    if not await search_ready() or not (paid or searxng_url()):
        return [], False
    location = place(country, region, city)
    done = await asyncio.to_thread(_done_searches, industry, location, "lane_search")
    size = int(os.getenv("LEADX_SEARCH_BATCH", "40"))
    lanes = [(template.format(domain=domain, industry=industry, location=location), city) for domain, template in lanes_by_search()]
    from app.integrations.prod.open_data import sub_places
    towns, zips = await sub_places(industry, country, region, city)
    spots = [(location, city)] + [(place(country, region, t), t) for t in towns] + [(f"{place(country, region, t)} {code}", t) for t, code in zips]
    # One search stops at about a hundred answers, so every town, neighbourhood and postcode is asked on its own.
    # Hundreds of places per order: asked of one's own search server only, never paid for. Paid map searches cover them, under a cap.
    sweep = [(template.format(industry=industry, location=spot), town)
             for template in (_SWEEP if searxng_url() else ()) for spot, town in spots]
    towns_of = dict(lanes[:size] + sweep + lanes[size:])  # the first batch of the whole place, then every spot, then the rest
    free_only = {q for q, _ in sweep} - {q for q, _ in lanes}
    todo = [q for q in towns_of if _key(q) not in done]
    spot_of = {template.format(industry=industry, location=spot): spot for template in (_SWEEP if sweep else ()) for spot, _ in spots}

    def told(left: list[str]) -> None:
        if progress is not None and spot_of:
            progress.update(areas=len(spots), areas_left=len({spot_of[q] for q in left if q in spot_of}))

    limit = int(os.getenv("LEADX_SEARCH_MONTHLY_LIMIT", "0"))
    claimed = True
    try:
        batch = await asyncio.to_thread(_claim_searches, industry, location, todo, size, limit)
    except Exception as exc:  # without a limit the search still runs; with one, an uncounted search could pass it
        logger.warning("searches could not be claimed: %s", type(exc).__name__)
        batch, claimed = [] if limit else todo[:size], False
    if not batch:
        told(todo)
        return [], False
    # The free service's engines refuse a burst, so it is asked two at a time. The paid one paces itself.
    gate = asyncio.Semaphore(2 if searxng_url() else len(batch))

    try:
        reached = await asyncio.to_thread(_pages_read, industry, location) if claimed else {}
    except Exception as exc:
        logger.warning("could not read the pages reached: %s", type(exc).__name__)
        reached = {}

    async def ask(q: str) -> list[dict]:
        async with gate:
            start = reached.get(_key(q), 0) + 1
            later = {"start": start} if start > 1 else {}
            return await (_search(q, **later) if paid and q not in free_only else _search(q, False, **later))

    results = await asyncio.gather(*(ask(q) for q in batch), return_exceptions=True)
    told(todo[len(batch):] + [q for q, r in zip(batch, results) if isinstance(r, BaseException)])
    failed = [r for r in results if isinstance(r, BaseException)]
    found, lists, partly = [], [], {}
    for query, rows in zip(batch, results):
        if isinstance(rows, BaseException):
            continue
        town = towns_of[query]
        got = [b for b in (business(r, industry, country, region, town) for r in rows) if b]
        lists += [r["link"] for r in rows if r.get("link") and is_list_page(str(r.get("title") or ""), industry) and _names_town(r, town)]
        found += got
        start = reached.get(_key(query), 0) + 1
        go_on = getattr(rows, "next_page", None)
        last = go_on - 1 if go_on else start + max(1, getattr(rows, "pages", 1)) - 1
        finished = go_on is None or go_on > _last_page()
        if not finished and last >= start:
            partly[_key(query)] = last
        # Each paid page is a call of its own against the monthly limit; the claim already counted one.
        extra = max(0, getattr(rows, "pages", 1) - 1) if getattr(rows, "paid", False) else 0
        await _record_global_coverage(industry, "lane_search", location, query, page_reached=last, raw_found=len(got), unique_new=0,
                                      exhausted=finished, calls=extra if claimed else extra + 1)
    if failed:
        if claimed:
            await asyncio.to_thread(_release_searches, industry, location, [q for q, r in zip(batch, results) if isinstance(r, BaseException)], "search failed")
        logger.warning("%s of %s searches failed: %s", len(failed), len(batch), type(failed[0]).__name__)
    found += await _read_lists(list(dict.fromkeys(lists)), country, region, city)
    found = drop_shared_phones(found)
    await _find_websites(found)
    await save_to_bank(found, industry, country)
    # Stop unless this batch is now remembered. A service that is down or out of credit, or a memory that cannot be
    # written, would otherwise ask for the same searches forever, and pay for them each time.
    remembered = await asyncio.to_thread(_done_searches, industry, location, "lane_search")
    saved = await asyncio.to_thread(_pages_read, industry, location) if partly else {}
    went_on = any(saved.get(q, 0) >= page for q, page in partly.items())
    return found, went_on or (len(todo) > len(batch) and any(_key(q) in remembered for q in batch))


async def search_location(industry: str, location: str, *, allow_paid_fallback: bool = True) -> list[dict]:
    """The next batch of lanes for a place as campaigns write it: "Austin, TX", "Leeds, United Kingdom" or "New Jersey".
    Gives canonical lead records. A lane problem never stops the other discovery the caller runs."""
    from app.integrations.prod.bulk_orders import to_lead
    from app.integrations.prod.exhaustive_discovery import _country_of
    from app.integrations.prod.send_policy import _STATE_NAMES
    parts = [p.strip() for p in str(location or "").split(",") if p.strip()]
    country = _country_of(location)
    if len(parts) > 1 and parts[-1].lower() in COUNTRY_NAMES:
        parts.pop()
    if not parts or not (allow_paid_fallback or searxng_url()):
        return []
    region, city = None, parts[0]
    if country == "US":
        region = _STATE_NAMES.get(parts[-1].lower()) or (parts[-1].upper() if parts[-1].upper() in _STATE_NAMES.values() else None)
        if region:
            city = parts[-2] if len(parts) > 1 else None
    try:
        raws, _ = await search_lanes(industry, country, region, city, **({} if allow_paid_fallback else {"paid": False}))
    except Exception as exc:
        logger.warning("search lanes failed: %s", type(exc).__name__)
        return []
    out = []
    for raw in raws:
        lead = to_lead(raw, industry, country)
        if lead:
            out.append({**lead, "company_name": lead["name"], "phone": lead["phone_e164"], "industry": industry, "sources_hit": [lead["source"]],
                        "source_ids": {lead["source"]: raw["id"]}, "source_mode": "serper"})
    return out


async def _read_lists(urls: list[str], country: str, region: Optional[str], city: Optional[str]) -> list[dict]:
    """Businesses on "top dentists in ..." pages. The directory reader checks robots.txt and stops at blocks."""
    from app.integrations.prod.directory_discovery import crawl_seed
    urls = urls[:int(os.getenv("LEADX_LIST_PAGES", "100"))]
    seen: set[str] = set()
    pages = await asyncio.gather(*(crawl_seed(url, seen=seen, cap=1000) for url in urls), return_exceptions=True)
    rows = []
    for url, page in zip(urls, pages):
        for rec in page if isinstance(page, list) else []:
            if rec.get("name") and (rec.get("phone") or rec.get("website")):
                rows.append({"id": norm_url(rec.get("detail_url") or f"{url}#{rec['name']}")[:300], "source": f"list:{rec.get('directory') or urlsplit(url).netloc}",
                             "name": rec["name"], "phone": rec.get("phone"), "email": rec.get("email"), "website": rec.get("website"),
                             "address": rec.get("address"), "city": city, "region": region, "source_url": url})
    return rows


def _sources(row: dict) -> list[str]:
    """Where a free row was found. Directory and register rows travel the "osm" lane without coming from OpenStreetMap."""
    hit = list(row.get("sources_hit") or []) or ["free"]
    return hit[1:] if len(hit) > 1 and hit[0] == "osm" and "osm" not in (row.get("source_ids") or {}) else hit


def _save_owners(sb, owners: list[dict]) -> None:
    """A register's owner reaches a lead already delivered without one. A name read earlier is never replaced."""
    from app.integrations.prod.suppression import drop_removed
    drop_removed([(o["lead_id"], o) for o in owners], sb)
    owners = [o for o in owners if o["owner_name"]]
    if not owners:
        return
    sb.table("enrichment").upsert(owners, on_conflict="lead_id", ignore_duplicates=True).execute()
    for o in owners:
        sb.table("enrichment").update({"owner_name": o["owner_name"]}).eq("lead_id", o["lead_id"]).is_("owner_name", "null").execute()


async def save_to_bank(raws: list[dict], industry: str, country: str) -> None:
    """Every business found is kept, so a later order for the same town gets it without searching again."""
    from app.integrations.prod.bulk_orders import drop_dead_mail, to_lead
    from app.layers.persistence_layer import upsert_global_batch
    from app.memory.supabase_client import get_supabase
    await drop_dead_mail(raws)
    leads = [x for x in (to_lead(r, industry, country) for r in raws) if x]
    for i in range(0, len(leads), 200):
        try:
            await upsert_global_batch(leads[i:i + 200])
            owners = [{"lead_id": x["id"], "owner_name": x["owner_name"]} for x in leads[i:i + 200] if x.get("id") and x.get("owner_name")]
            if owners:
                await asyncio.to_thread(_save_owners, get_supabase(), owners)
        except Exception as exc:  # the order itself still has these rows
            logger.warning("could not save %s found businesses: %s", len(leads[i:i + 200]), type(exc).__name__)


async def free_routes(industry: str, country: str, region: Optional[str], city: Optional[str], *, only: tuple = (), budget: Optional[float] = None,
                      just_opened: bool = False) -> list[dict]:
    """State registers, healthcare register, city licences, Companies House, directory sites and OpenStreetMap.
    A route that answered for this industry and place in the last 30 days is not asked again: the bank has its rows.
    ``budget`` is how long to wait. A source cut off by time is not remembered, so it is asked again."""
    from app.integrations.prod import bulk_orders
    from app.integrations.prod.free_discovery import discover_free
    location = place(country, region, city)

    async def fresh(name: str) -> bool:
        return not await asyncio.to_thread(_done_searches, industry, location, f"route:{name}")

    async def remember(name: str, found: int, error: Optional[str] = None) -> None:
        await _record_global_coverage(industry, f"route:{name}", location, "all", page_reached=1, raw_found=found, unique_new=0, exhausted=not error, error=error)

    rows: list[dict] = []
    try:
        if not only and (await fresh("registers") or just_opened):
            registers = await bulk_orders.register_places(industry, country, region, city)
            await remember("registers", len(registers))
            rows += registers
        # A "just opened" order keeps no opening dates from the bank, so the licence route is read again.
        wanted = tuple([name for name in (only or FREE_ROUTES) if await fresh(name) or (just_opened and name == "city_records")])
        if wanted:
            stats: dict = {}
            got = await discover_free(industry, location, only=wanted, stats=stats, budget_seconds=budget or float(os.getenv("LEADX_FREE_DISCOVERY_SECONDS", "90")))
            for name in wanted:
                if name in stats and not stats[name].get("timed_out"):
                    await remember(name, int(stats[name].get("rows") or 0), stats[name].get("error"))
            rows += [{"id": r.get("fingerprint") or f"{r.get('name')}|{r.get('address')}", "source": _sources(r)[0], "found_in": _sources(r), "name": r.get("name"),
                      "phone": r.get("phone_e164") or r.get("phone"), "website": r.get("website"), "email": r.get("email"), "address": r.get("address"),
                      "city": r.get("city"), "region": r.get("state") or region, "owner_name": r.get("owner_name"), "owner_title": r.get("owner_title"),
                      "email_filed": r.get("email_filed"), "opened_at": r.get("opened_at"),
                      "source_url": r.get("source_url"), "socials": list((r.get("social_links") or {}).values())} for r in got]
    except Exception as exc:  # the order still gets everything the other routes found
        logger.warning("free routes failed: %s", type(exc).__name__)
    await save_to_bank(rows, industry, country)
    return rows


def sweep_seconds() -> float:
    """The background read waits far longer than an order that is ready to deliver, so long lists are read to the end."""
    return float(os.getenv("LEADX_SWEEP_SECONDS", "900"))


async def town_directories(industry: str, country: str, region: str, towns: list[str], *, budget: Optional[float] = None) -> list[dict]:
    """The directories list businesses by town, so an order for a whole state reads its biggest towns. No search key is needed."""
    pages = await asyncio.gather(*(free_routes(industry, country, region, town, only=("directories",), budget=budget) for town in towns))
    return [row for page in pages for row in page]


def _places_read(industry: str, source: str) -> set[str]:
    from app.memory.supabase_client import get_supabase
    since = (datetime.now(timezone.utc) - timedelta(days=int(os.getenv("SERPER_SEARCH_MEMORY_DAYS", "30")))).isoformat()
    return {r["location_key"] for r in _all(lambda: get_supabase().table("global_discovery_coverage").select("location_key").match(
        {"vertical_key": industry.strip().lower(), "source": source}).eq("exhausted", True).gte("last_run_at", since))}


async def every_town_directory(industry: str, country: str, region: Optional[str], city: Optional[str], *, into: Optional[list] = None,
                               progress: Optional[dict] = None) -> bool:
    """The directory pages of the next few towns and neighbourhoods inside the order's place. True while some are left.
    What they list is added to ``into``."""
    if country != "US" or not region:  # the directories are American, and their page addresses need the state
        return False
    from app.integrations.prod.open_data import sub_places
    towns, _ = await sub_places(industry, country, region, city)
    if not towns:
        return False
    read = await asyncio.to_thread(_places_read, industry, "route:directories")
    todo = [t for t in towns if place(country, region, t).lower() not in read]
    batch = todo[:int(os.getenv("LEADX_DIRECTORY_TOWNS", "5"))]
    if progress is not None and "areas" not in progress:  # the search sweep counts finer areas, so its numbers stay
        progress.update(areas=len(towns), areas_left=len(todo) - len(batch))
    if not batch:
        return False
    found = await town_directories(industry, country, region, batch, budget=sweep_seconds())
    if into is not None:
        into += found or []
    after = await asyncio.to_thread(_places_read, industry, "route:directories")
    # A batch that could not be read at all would be picked again for ever: stop until the next order.
    return len(todo) > len(batch) and any(place(country, region, t).lower() in after for t in batch)


async def paid_connectors(industry: str, country: str, region: Optional[str], city: Optional[str]) -> list[dict]:
    """Only the providers the operator has given both a key and an address for."""
    from app.integrations.prod.discovery_catalog import discover_connector_catalog
    if paid_fallback_mode() == "never":
        return []
    location = place(country, region, city)
    if await asyncio.to_thread(_done_searches, industry, location, "route:connectors"):
        return []
    try:
        found, _ = await discover_connector_catalog(industry, location)
    except Exception as exc:
        logger.info("paid connectors skipped: %s", type(exc).__name__)
        return []
    await _record_global_coverage(industry, "route:connectors", location, "all", page_reached=1, raw_found=len(found), unique_new=0, exhausted=True)
    rows = [{"id": r["fingerprint"], "source": r.get("source"), "name": r.get("name"), "phone": r.get("phone"), "website": r.get("website"),
             "email": r.get("email"), "address": r.get("address"), "city": r.get("city"), "region": r.get("state") or region,
             "source_url": r.get("website")} for r in found]
    await save_to_bank(rows, industry, country)
    return rows


async def route_status() -> list[dict]:
    """The report over everything the search memory holds, for the admin screen."""
    from app.memory.supabase_client import get_supabase

    def rows(filtered):
        return _all(lambda: filtered(get_supabase().table("global_discovery_coverage").select("source,query_key,raw_found,runs,last_error")))

    memory = await asyncio.to_thread(lambda: rows(lambda q: q.eq("source", "lane_search")) + rows(lambda q: q.like("source", "route:%")))
    return report(memory, searchable=await search_ready())


def report(rows: list[dict], env: Optional[dict] = None, *, searchable: bool = False) -> list[dict]:
    """One line per route from the search memory rows: works, needs key, blocked, no results or not run yet."""
    env = os.environ if env is None else env
    seen: dict[str, dict] = {}
    for row in rows:
        source = str(row.get("source") or "")
        if source == "lane_search":
            site = re.match(r"site:(\S+)", str(row.get("query_key") or ""))
            source = site.group(1) if site else ""
        elif source.startswith("route:"):
            source = source[6:]
        else:
            continue
        total = seen.setdefault(source, {"found": 0, "runs": 0, "error": None})
        total["found"] += int(row.get("raw_found") or 0)
        total["runs"] += int(row.get("runs") or 0)
        total["error"] = row.get("last_error") or total["error"]
    lanes: dict[str, set] = {}
    for (domain, _), names in lanes_by_search().items():
        lanes.setdefault(domain, set()).update(names)

    def line(route: str, kind: str, lane_count: int, needs: Optional[str]) -> dict:
        got = seen.get(route)
        if needs:
            status = "needs key"
        elif not got:
            status = "not run yet"
        elif got["found"]:
            status = "works"
        else:
            status = "blocked" if got["error"] and re.search("block|403|captcha", got["error"], re.I) else "failed" if got["error"] else "no results"
        return {"route": route, "kind": kind, "lanes": lane_count, "status": status, "needs": needs, "found": got["found"] if got else 0}

    search_key = None if searchable or env.get("SEARXNG_URL") or env.get("SERPER_API_KEY") else "SERPER_API_KEY"
    out = [line(name, "free", 1, "COMPANIES_HOUSE_API_KEY" if name == "companies_house" and not env.get("COMPANIES_HOUSE_API_KEY") else None)
           for name in FREE_ROUTES]
    from app.integrations.prod.public_registers import OPEN
    out += [line(f"register:{name}", "free", 1, None) for name in [*OPEN, "ca_contractors"]]
    out += [line(domain, "search", len(names), search_key) for domain, names in lanes.items()]
    for source in DISCOVERY_SOURCES:
        if source.mode == "connector":
            url = f"LEADX_DISCOVERY_{source.name.upper()}_URL"
            missing = next((k for k in (source.env_key, url) if k and not env.get(k)), None)
            out.append(line(source.name, "paid", 6, missing))
    return out
