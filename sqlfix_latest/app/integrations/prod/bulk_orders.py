"""Bulk orders: 500 to 50,000 leads in one request.

Two steps. First the list: businesses come from open data, best first, are saved as ``bulk_order_items`` and delivered in parts of 500
by the database function ``leadx_bulk_deliver`` (one transaction per part: opt-outs, duplicates, quota, CRM). Then the fill-in: the
websites of delivered leads are read in small groups. Each step is a short job that queues the next one, so a crash repeats one part and
one customer's 50,000 does not hold a worker that another customer needs.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.integrations.prod import routes
from app.integrations.prod import area
from app.integrations.prod.industry_terms import same_trade
from app.integrations.prod.open_data import country_places
from app.integrations.prod.public_registers import add_florida_owners, name_key, register_places
from app.integrations.prod.utils import extract_domain, normalize_email, normalize_phone
from app.services.aio import to_async

logger = logging.getLogger("lead_engine.bulk_orders")

PART = 500
MAX_ACTIVE = 2          # unfinished orders per customer
SLICE_SECONDS = 20.0    # how long one job may deliver before it lets other jobs run
FILL_LANES = min(8, max(1, int(os.getenv("LEADX_BULK_FILL_LANES", "2"))))  # website-reading jobs per order at the same time
FILL_GROUP = 40
_DB_EMAIL = re.compile(r"[a-z0-9._%+\-]{1,64}@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,24}")  # leads_global_email_format_chk
# Hosts that many businesses share. Their address is kept as the website, but it does not identify a company.
_SHARED_HOSTS = ("facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "tiktok.com", "youtube.com", "yelp.com", "linktr.ee",
                 "business.site", "sites.google.com", "google.com", "wixsite.com", "wordpress.com", "blogspot.com", "weebly.com", "square.site",
                 "godaddysites.com", "wa.me", "t.me", "bit.ly", "booksy.com", "vagaro.com", "doctolib.fr", "treatwell.co.uk", "justdial.com",
                 "indiamart.com", "practo.com", "zocdoc.com", "healthgrades.com", "flexbook.me",
                 "modento.io", "fresha.com", "mindbodyonline.com", "setmore.com", "acuityscheduling.com")


def _sb():
    from app.memory.supabase_client import get_supabase
    return get_supabase()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _phone(value: Any, country: str) -> tuple[Optional[str], Optional[str]]:
    """(normalised, E.164). A number without + is read as a number of its own country."""
    if not value:
        return None, None
    try:
        import phonenumbers
        parsed = phonenumbers.parse(str(value), country)
        if not phonenumbers.is_valid_number(parsed):
            return None, None
        e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    except Exception:  # not a phone number
        return None, None
    normal = normalize_phone(e164)
    return (normal, e164) if normal else (None, None)


def to_lead(raw: dict, vertical: str, country: str) -> Optional[dict]:
    """One open-data business as the record the database function expects, or None when it has no usable name."""
    from app.integrations.prod.enricher import _email_belongs
    from app.integrations.prod.field_extract import _email_ok, classify_social
    from app.integrations.prod.free_discovery import _JUNK_NAME
    from app.integrations.prod.quality import score_lead_detailed
    from app.integrations.prod.utils import fingerprint
    name = re.sub(r"\s+", " ", str(raw.get("name") or "").replace("\x00", "")).strip()[:200]
    if len(name) < 2 or _JUNK_NAME.match(name):
        return None
    phone, e164 = _phone(raw.get("phone"), country)
    website = str(raw.get("website") or "").replace("\x00", "").strip() or None
    if website and not website.startswith("http"):
        website = "https://" + website
    domain = extract_domain(website)
    if domain and any(domain == h or domain.endswith("." + h) for h in _SHARED_HOSTS):
        domain = None
    email = normalize_email(raw.get("email"))
    if email and not (_DB_EMAIL.fullmatch(email) and _email_ok(email, domain or "")[0]
                      and (raw.get("email_filed") == email or _email_belongs(email, domain, name))):
        email = None  # often a directory's or another company's address
    region = str(raw.get("region") or "").removeprefix(country + "-") or None
    clean = {k: str(raw[k]).replace("\x00", "").strip() for k in ("street", "city", "postcode") if raw.get(k)}
    lead = {
        "name": name, "phone_normalized": phone, "phone_e164": e164, "website": website, "website_domain": domain, "email": email,
        "address": raw.get("address") or ", ".join(x for x in (clean.get("street"), clean.get("city"), region, clean.get("postcode")) if x)[:500] or None,
        "city": clean.get("city"), "state": region, "category": vertical, "source": "+".join(raw.get("found_in") or [raw.get("source") or "overture"]),
        "source_url": raw.get("source_url") or (None if raw.get("source") not in (None, "overture") else f"https://explore.overturemaps.org/?feature=places.place.{raw['id']}"),
        "owner_name": raw.get("owner_name"),
        "fingerprint": fingerprint(name, e164, website),
        "raw_data": {"source_id": f"{raw.get('source') or 'overture'}:{raw['id']}", "country": country, "category": raw.get("category"), "confidence": raw.get("confidence"),
                     **({"searched": raw["searched"]} if raw.get("searched") else {}),
                     **({"opened_at": str(raw["opened_at"])[:10]} if raw.get("opened_at") else {}),
                     **({"owner_title": str(raw["owner_title"])[:120], "owner_title_of": raw["owner_name"]} if raw.get("owner_title") and raw.get("owner_name") else {}),
                     "social_links": {s["platform"]: s["url"] for s in map(classify_social, raw.get("socials") or []) if s}},
    }
    if not domain and not phone:
        # Without a phone or own website the usual fingerprint is only the name, so two "City Dental" in different towns would be one.
        lead["fingerprint"] = fingerprint(f"{name}|{lead['address'] or raw['id']}", None, website)
    score, tier, reasoning, *_ = score_lead_detailed({**lead, "phone": e164, "business_status": "OPERATIONAL"}, vertical)
    lead.update(score=int(score), tier=tier if tier in {"A", "B", "C"} else "C", reasoning=str(reasoning)[:500])
    return lead


def _has(lead: dict, contact: str) -> bool:
    """The contact the customer pays for must still be there after cleaning."""
    return bool({"phone": lead.get("phone_normalized"), "email": lead.get("email"), "website": lead.get("website"),
                 "any": lead.get("phone_normalized") or lead.get("email") or lead.get("website")}[contact])


# ---------------------------------------------------------------- jobs
def _next(order: dict, kind: str, step: str, *, lane: int = 0, priority: int = 0, **more: Any) -> None:
    from app.integrations.prod import jobs
    jobs.submit(kind, {"order_id": order["id"], "tenant_id": order["tenant_id"], "lane": lane, **more}, tenant_id=order["tenant_id"],
                idempotency_key=f"bulk:{order['id']}:{step}", operation_kind=kind, actor_scope=order["id"], priority=priority, created_by="bulk-order")


def _priority(order: dict) -> int:
    """Small orders go first."""
    return 2 if order["requested"] <= 500 else 1 if order["requested"] <= 5000 else 0


def _load(order_id: str) -> Optional[dict]:
    rows = _sb().table("bulk_orders").select("*").eq("id", order_id).limit(1).execute().data or []
    return rows[0] if rows else None


def _update(order_id: str, **values: Any) -> None:
    _sb().table("bulk_orders").update({**values, "updated_at": _now()}).eq("id", order_id).execute()


def _used_before(order: dict) -> int:
    """Businesses this customer already received for the same search. They come first again, so the first page must reach past them."""
    q = _sb().table("bulk_orders").select("delivered").eq("tenant_id", order["tenant_id"]).neq("id", order["id"])
    for k in ("vertical", "country", "region", "city"):
        q = q.eq(k, order[k]) if order.get(k) else q.is_(k, "null")
    return sum(int(r["delivered"] or 0) for r in q.execute().data or [])


def _chains_last(found: list[tuple]) -> list[tuple]:
    """A chain's outlets go to the back of the queue, so local businesses are delivered first. None is dropped.
    Three or more with one website or one name count as a chain."""
    def keys(lead: Optional[dict]) -> list[str]:
        return [k for k in (lead and lead.get("website_domain"), lead and re.sub(r"\W|\d", "", lead["name"].lower())) if k]

    counts: dict[str, int] = {}
    for _, lead in found:
        for k in set(keys(lead)):
            counts[k] = counts.get(k, 0) + 1
    return sorted(found, key=lambda pair: any(counts[k] >= 3 for k in keys(pair[1])))


MATCH_ROWS = 20000  # how much map data other sources are matched against
# How long the first delivery waits for slow sources when the map data can already fill the order. 0 waits for all of them.
FIRST_WAIT = float(os.getenv("LEADX_FIRST_SOURCE_SECONDS", "12"))


def _match_keys(raw: dict) -> list:
    digits = re.sub(r"\D", "", str(raw.get("phone") or ""))[-9:]
    name = name_key(raw.get("name"))
    post = re.findall(r"\b\d{5}\b|\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b", f"{raw.get('address') or ''} {raw.get('postcode') or ''}".upper())
    return ([digits] if len(digits) == 9 else []) + ([(name, post[-1].replace(" ", ""))] if name and post else [])


def _join(page: list[dict], extra: list[dict], rest: list[dict] = []) -> list[dict]:
    """One row for a business that several sources know: the same phone, or the same name at the same postcode. Its empty
    fields are filled from the others. Rows of one source are never joined, so branches of a chain stay apart."""
    out, index, listed = list(page), {}, {id(r) for r in page}
    found: dict = {}  # id(row) -> sources that know it

    def add(row: dict) -> None:
        found.setdefault(id(row), list(row.get("found_in") or [row.get("source") or "overture"]))
        for key in _match_keys(row):
            index.setdefault(key, row)

    for row in [*page, *rest]:
        add(row)
    for row in extra:
        sources = row.get("found_in") or [row.get("source") or "overture"]
        match = next((index[k] for k in _match_keys(row) if k in index and not set(sources) & set(found[id(index[k])])), None)
        if match is None:
            out.append(row)
            listed.add(id(row))
            add(row)
            continue
        found[id(match)].extend(sources)
        for key in ("phone", "website", "email", "email_filed", "socials"):
            if not match.get(key) and row.get(key):
                match[key] = row[key]
        if not match.get("owner_name") and row.get("owner_name"):
            match["owner_name"], match["owner_title"] = row["owner_name"], row.get("owner_title")
        match["found_in"] = found[id(match)]
        if id(match) not in listed:
            out.append(match)
            listed.add(id(match))
    return out


def _best_first(raws: list[dict]) -> list[dict]:
    """The businesses with the most ways to reach a named person go first."""
    return sorted(raws, key=lambda r: -sum(bool(r.get(k)) for k in ("email", "website", "phone", "owner_name")))


def _one_per_desk(raws: list[dict]) -> tuple[list[dict], set]:
    """Same phone at the same postcode is one place to call: a practice listed once more for each person working there.
    The first listing stays and takes what the others know; returns the rows and the ids() of the repeats."""
    first, out, repeats = {}, [], set()
    for raw in raws:
        keys = _match_keys(raw)
        post = next((k[1] for k in keys if isinstance(k, tuple)), None)
        if not (post and isinstance(keys[0], str)):
            out.append(raw)
            continue
        i = first.setdefault((keys[0], post), len(out))
        if i < len(out):
            out[i] = {**out[i], **{k: raw[k] for k in ("website", "email", "socials") if raw.get(k) and not out[i].get(k)}}
            repeats.add(id(raw))
        out.append(raw)
    return out, repeats


def _saved_desks(order_id: str) -> list[dict]:
    """Name, phone and address of the businesses this order already holds, so a repeat on a later page is seen."""
    out: list[dict] = []
    while True:
        rows = (_sb().table("bulk_order_items").select("name:lead->>name,phone:lead->>phone_e164,address:lead->>address").eq("order_id", order_id)
                .neq("state", "rejected").order("source_id").range(len(out), len(out) + 999).execute().data or [])
        out += rows
        if len(rows) < 1000:
            return out


MAIL_CHECK_SECONDS = 10


async def drop_dead_mail(raws: list[dict]) -> None:
    """Removes an address whose domain cannot take mail (no such domain, or it refuses mail). A failed lookup keeps it."""
    from app.integrations.prod.contact_verification_mesh import _mx_hosts
    if os.getenv("LEADX_DISCOVERY_DNS_CHECK", "1") == "0":
        return
    domains: dict[str, list[dict]] = {}
    for raw in raws:
        email = normalize_email(raw.get("email"))
        if email:
            domains.setdefault(email.rsplit("@", 1)[1], []).append(raw)
    if not domains:
        return
    gate = asyncio.Semaphore(20)

    async def check(domain: str, rows: list[dict]) -> None:
        async with gate:
            if await _mx_hosts(domain) == []:
                for row in rows:
                    row["email"] = None

    # shortcut: a batch waits MAIL_CHECK_SECONDS at most and keeps what is unchecked; the send step checks again.
    _, late = await asyncio.wait([asyncio.create_task(check(d, rows)) for d, rows in domains.items()], timeout=MAIL_CHECK_SECONDS)
    for task in late:
        task.cancel()


async def _save(order: dict, raws: list[dict]) -> None:
    await drop_dead_mail(raws)
    await asyncio.to_thread(_save_items, order, raws)


def _save_items(order: dict, raws: list[dict]) -> None:
    rows, order_id = [], order["id"]
    add_florida_owners(raws)
    old = _saved_desks(order_id)
    raws, repeats = _one_per_desk(old + raws)
    raws = raws[len(old):]
    for n, (raw, lead) in enumerate(_chains_last([(raw, to_lead(raw, order["vertical"], order["country"])) for raw in raws])):
        reason = "no_usable_name" if lead is None else "duplicate" if id(raw) in repeats else None if _has(lead, order["require_contact"]) else "contact_not_usable"
        rows.append({"order_id": order_id, "source_id": f"{raw.get('source') or 'overture'}:{raw['id']}", "seq": int(order["scanned"]) + n,
                     "lead": lead or {"name": raw.get("name")}, "state": "rejected" if reason else "waiting", "reason": reason})
    for i in range(0, len(rows), 1000):
        _sb().table("bulk_order_items").upsert(rows[i:i + 1000], on_conflict="order_id,source_id", ignore_duplicates=True, returning="minimal").execute()


def _spent(key: dict) -> int:
    try:
        rows = _sb().table("global_discovery_coverage").select("calls").match(key).limit(1).execute().data or []
    except Exception as exc:  # like the rest of the search memory: the order goes on, still held to this read's budget
        logger.warning("search spend not read: %s", type(exc).__name__)
        return 0
    return int(rows[0].get("calls") or 0) if rows else 0


async def _maps_places(order: dict, short: int, zone: Optional[area.Area] = None) -> list[dict]:
    """Serper Maps, paid and so last: only for what saved and free businesses did not cover, and only with a key."""
    from app.integrations.prod.continuous_discovery import expand_queries
    from app.integrations.prod.exhaustive_discovery import COUNTRY_NAMES, _record_global_coverage, serper_maps_exhaustive
    from app.integrations.prod.key_pool import has_key
    if not await has_key("serper"):
        return []
    from app.integrations.prod.open_data import sub_places
    country = next((name.title() for name, code in COUNTRY_NAMES.items() if code == order["country"]), order["country"])
    region, city = order.get("region"), order.get("city")
    location = ", ".join(x for x in (city, region, country) if x)
    towns, zips = await sub_places(order["vertical"], order["country"], region, city)
    # The place as a whole first, then each postcode and town in it: one map search stops near 120 businesses.
    spots = [location] + [", ".join(x for x in (town, f"{region or ''} {code}".strip(), country) if x) for town, code in zips]
    spots += [", ".join(x for x in (town, region, country) if x) for town in towns]
    # What one order may spend, over all its reads together: two searches for every ten businesses asked for.
    spend = {"vertical_key": order["vertical"].strip().lower(), "source": "order_maps", "location_key": str(order["id"]).lower(), "query_key": "spend"}
    cap = -(-order.get("requested", short) // 10) * 2
    spent = await asyncio.to_thread(_spent, spend)
    budget, calls, rows = min(cap - spent, -(-short // 10) * 2), 0, []
    try:
        for spot in spots:
            if calls >= budget or len(rows) >= short:
                break
            words = expand_queries(order["vertical"])
            found = await serper_maps_exhaustive(order["vertical"], spot, words if spot == location else words[:2],
                                                 max_calls=budget - calls, country=order["country"])
            calls += getattr(found, "contract", {}).get("calls", 0)
            rows += found
    except Exception as exc:  # the order still gets everything the other sources found
        logger.warning("maps top-up failed for order %s: %s", order["id"], type(exc).__name__)
    if calls:
        await _record_global_coverage(*spend.values(), page_reached=0, raw_found=len(rows), unique_new=0, exhausted=False, calls=calls)
    return [{"id": r.get("google_place_id") or r["fingerprint"], "source": "maps_serper", "name": r.get("name"),
             "phone": r.get("phone_e164") or r.get("phone"), "website": r.get("website"), "address": r.get("address"),
             "city": r.get("city"), "region": r.get("state"), "source_url": r.get("website"),
             "searched": (r.get("raw_data") or {}).get("searched")} for r in rows
            if "CLOSED" not in str(r.get("business_status") or "").upper() and _inside(order, r, zone)]


def _inside(order: dict, row: dict, zone: Optional[area.Area] = None) -> bool:
    """Maps also returns neighbouring towns, which a city or state order did not ask for."""
    city = (order.get("city") or "").strip().lower()
    if city and zone:  # its boroughs and neighbourhoods are the city too
        return zone.has(row)
    if city:
        return city == str(row.get("city") or "").lower() or city in str(row.get("address") or "").lower()
    region = str(order.get("region") or "").removeprefix(order["country"] + "-").lower()
    return not region or not row.get("state") or str(row["state"]).lower() == region


STALE_DAYS = 90
SITE_CHECKS = 30  # websites asked at once


async def _website_gone(url: str) -> bool:
    """Only an address that no longer exists counts. A slow or refusing site proves nothing."""
    from app.integrations.prod.net_safety import safe_get
    response, error = await safe_get(url, timeout=8.0, max_bytes=20_000)
    if error == "blocked:dns_failure":  # one resolver hiccup is not a vanished site
        await asyncio.sleep(1.0)
        response, error = await safe_get(url, timeout=8.0, max_bytes=20_000)
    return error == "blocked:dns_failure" or (response is not None and response.status_code in (404, 410))


async def _refresh_saved(order: dict) -> None:
    """Saved businesses are scored for this order, and one not checked for 90 days must still have its website."""
    from app.integrations.prod.quality import score_lead_detailed
    stale_before = datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)
    gate, after = asyncio.Semaphore(SITE_CHECKS), -1

    async def check(item: dict, gone: set) -> None:
        async with gate:
            if await _website_gone(item["lead"]["website"]):
                gone.add(item["source_id"])

    while True:
        items = await asyncio.to_thread(lambda: _sb().table("bulk_order_items").select("source_id,seq,lead").eq("order_id", order["id"])
                                        .eq("state", "waiting").like("source_id", "bank:%").gt("seq", after).order("seq").limit(1000).execute().data or [])
        items_left = [i for i in items if not i["lead"].get("scored")]
        if not items:
            return
        after = items[-1]["seq"]
        ids = [i["source_id"][5:] for i in items_left]
        seen = {}
        for n in range(0, len(ids), 200):
            for r in await asyncio.to_thread(lambda: _sb().table("leads_global").select("id,last_verified_at,last_discovered_at").in_("id", ids[n:n + 200]).execute().data or []):
                seen[r["id"]] = r.get("last_verified_at") or r.get("last_discovered_at")
        stale = [i for i in items_left if i["lead"].get("website") and seen.get(i["source_id"][5:])
                 and datetime.fromisoformat(seen[i["source_id"][5:]].replace("Z", "+00:00")) < stale_before]
        gone: set = set()
        await asyncio.gather(*(check(i, gone) for i in stale))
        rows = []
        for i in items_left:
            lead = i["lead"]
            score, tier, reasoning, *_ = score_lead_detailed({**lead, "phone": lead.get("phone_e164"), "business_status": "OPERATIONAL"}, order["vertical"])
            lead.update(score=int(score), tier=tier if tier in {"A", "B", "C"} else "C", reasoning=str(reasoning)[:500], scored=True)
            dead = i["source_id"] in gone
            rows.append({"order_id": order["id"], "source_id": i["source_id"], "seq": i["seq"], "lead": lead,
                         "state": "rejected" if dead else "waiting", "reason": "website_gone" if dead else None})
        if rows:
            await asyncio.to_thread(lambda: _sb().table("bulk_order_items").upsert(rows, on_conflict="order_id,source_id", returning="minimal").execute())
        alive = [i["source_id"][5:] for i in stale if i["source_id"] not in gone]
        for n in range(0, len(alive), 200):
            await asyncio.to_thread(lambda: _sb().table("leads_global").update({"last_verified_at": _now()}).in_("id", alive[n:n + 200]).execute())


async def _town_routes(order: dict, cities: list, budget: Optional[float] = None) -> list[dict]:
    """A whole-state order: the directories of the towns where most of these businesses are."""
    if order["country"] != "US" or not order.get("region") or order.get("city"):
        return []
    named = Counter(str(c or "").strip().title() for c in cities)
    named.pop("", None)
    biggest = [town for town, _ in named.most_common(int(os.getenv("LEADX_DIRECTORY_TOWNS", "5")))]
    return await routes.town_directories(order["vertical"], "US", order["region"], biggest, **({"budget": budget} if budget else {}))


async def _find_just_opened(order: dict) -> dict:
    """Only licence registers say when a business opened, so only they are read."""
    zone = await area.resolve(order["country"], order.get("region"), order.get("city"))
    since = (datetime.now(timezone.utc) - timedelta(days=order["opened_within_days"])).date().isoformat()
    rows = await routes.free_routes(order["vertical"], order["country"], order.get("region"), order.get("city"), budget=routes.sweep_seconds(),
                                    just_opened=True)
    raws = [r for r in rows if str(r.get("opened_at") or "")[:10] >= since and _inside(order, r, zone)]
    await _save(order, raws)
    change = {"scanned": len(raws), "source_done": True, "status": "delivering", "updated_at": _now()}
    await asyncio.to_thread(lambda: _sb().table("bulk_orders").update(change).eq("id", order["id"]).eq("status", "finding").execute())
    return {**order, **change}


async def _find(order: dict) -> dict:
    """Saved businesses first, then the next page of the free sources, then Maps. A repeat after a crash reads the same page,
    and rows that exist are left alone."""
    need = order["requested"] - order["delivered"]
    if order.get("opened_within_days"):
        return await _find_just_opened(order)
    size = need + need // 3 + 300
    zone = await area.resolve(order["country"], order.get("region"), order.get("city"))
    bank = {"p_order_id": order["id"], "p_n": size, "p_trades": same_trade(order["vertical"]),  # and the city's boroughs and neighbourhoods
            "p_towns": list(zone.names) if zone and order.get("city") else None}
    waiting = (await asyncio.to_thread(lambda: _sb().rpc("leadx_bulk_from_bank", bank).execute())).data or 0
    await _refresh_saved(order)
    if waiting >= need:  # enough saved already: no source is read
        await asyncio.to_thread(lambda: _sb().rpc("leadx_rank_order", {"p_order_id": order["id"]}).execute())
        change = {"status": "delivering", "updated_at": _now()}
        await asyncio.to_thread(lambda: _sb().table("bulk_orders").update(change).eq("id", order["id"]).eq("status", "finding").execute())
        return {**order, **change}
    size = max(size, order["scanned"]) if order["scanned"] else size + await asyncio.to_thread(_used_before, order)
    where = (order["vertical"], order["country"], order.get("region"), order.get("city"))

    async def others(budget: Optional[float] = None) -> list[dict]:
        return [r for r in await routes.free_routes(*where, **({"budget": budget} if budget else {})) if _inside(order, r, zone)]

    async def later() -> list[dict]:
        return []

    mapped_read = asyncio.ensure_future(country_places(*where, order["require_contact"], offset=order["scanned"],
                                                       limit=size if order["scanned"] else max(size, MATCH_ROWS)))

    async def towns(budget: Optional[float] = None) -> list[dict]:
        found = await _town_routes(order, [r.get("city") for r in await mapped_read], budget)
        return [r for r in found if _inside(order, r, zone)]

    # An order's first page asks every free route, not only the map data: what they know is joined onto the same business.
    pool, extra, local = await asyncio.gather(mapped_read, later() if order["scanned"] else others(FIRST_WAIT),
                                              later() if order["scanned"] else towns(FIRST_WAIT))
    extra = extra + local
    page = pool[:size]
    mapped = len(page)
    done = mapped < size
    progress: dict = {}
    if FIRST_WAIT and not order["scanned"] and waiting + mapped < need:  # map data cannot fill it: the slow sources get their full time
        extra = extra + await others() + await towns()
    if done and order["scanned"]:  # map data is used up
        extra = await others()
    raws = _best_first(_join(page, extra, pool[size:])) if extra else page
    if done:  # then Maps, then the search lanes a batch at a time
        if waiting + len(raws) < need:
            raws += await _maps_places(order, need - waiting - len(raws), zone)
        if waiting + len(raws) < need:
            raws += await routes.paid_connectors(*where)
        if waiting + len(raws) < need:
            found, more = await routes.search_lanes(*where, progress=progress)
            raws += found
            # Still short: the directories town by town, into this order. The first delivery does not wait for them.
            if order["delivered"] or not raws:
                late: list = []
                more = await routes.every_town_directory(*where, into=late, progress=progress) or more
                raws += [r for r in late if _inside(order, r, zone)]
            else:
                more = True
            done = not more
    await _save(order, raws)
    await asyncio.to_thread(lambda: _sb().rpc("leadx_rank_order", {"p_order_id": order["id"]}).execute())
    change = {"scanned": order["scanned"] + (len(raws) if done else mapped), "source_done": done,  # an unfinished map read resumes after its own rows
              "status": "delivering", "updated_at": _now(), **({"progress": progress} if progress else {})}
    # Only a still-running order moves on: the customer may have stopped it during the read.
    await asyncio.to_thread(lambda: _sb().table("bulk_orders").update(change).eq("id", order["id"]).eq("status", "finding").execute())
    return {**order, **change}


async def run(payload: dict) -> dict:
    """Job ``bulk.run``: find and deliver for a short time, then queue the rest of the same order."""
    order = await asyncio.to_thread(_load, str(payload["order_id"]))
    if not order:
        return {"ok": True, "status": "missing"}
    started = time.monotonic()
    while order["status"] in {"finding", "delivering"}:
        if order["status"] == "finding":
            await _find(order)
        await asyncio.to_thread(lambda: _sb().rpc("leadx_bulk_deliver", {"p_order_id": order["id"], "p_limit": PART}).execute())
        order = await asyncio.to_thread(_load, order["id"])
        if order["status"] in {"finding", "delivering"} and time.monotonic() - started > SLICE_SECONDS:
            await asyncio.to_thread(_next, order, "bulk.run", f"run:{order['delivered']}:{order['scanned']}:{int(time.time())}", priority=_priority(order))
            break
    if order["status"] == "completed":
        await asyncio.to_thread(lambda: _sb().rpc("leadx_bulk_tidy", {"p_order_id": order["id"]}).execute())
    if order["status"] == "completed":  # the routes this order did not need still run, and fill the bank for the next one
        await asyncio.to_thread(_next, order, "bulk.sweep", "sweep:0", priority=-2)
    # CRM, webhook and automations. Leads whose website is still to be read go out from ``fill``, with what was found.
    if order["delivered"] and order["status"] in {"completed", "quota", "stopped"}:
        done = order["delivered"]
        await asyncio.to_thread(_next, order, "bulk.out", f"out:{done}", priority=-1, run=done, no_website=bool(order["fill_in"]))
        if not order["fill_in"]:
            await asyncio.to_thread(_next, order, "bulk.ready", f"ready:{done}")
    # Lanes that are still running also pick up leads delivered later.
    if order["fill_in"] and order["delivered"] and (order["fill_done"] or not order["fill_at"]) and order["status"] in {"completed", "quota", "stopped"}:
        await asyncio.to_thread(start_fill, order)
    return {"ok": True, "status": order["status"], "delivered": order["delivered"]}


async def sweep(payload: dict) -> dict:
    """Job ``bulk.sweep``: run what has not run lately for this industry and place, one batch per job."""
    order = await asyncio.to_thread(_load, str(payload["order_id"]))
    if not order:
        return {"ok": True, "status": "missing"}
    where = (order["vertical"], order["country"], order.get("region"), order.get("city"))
    free = bool(payload.get("free"))  # a top-up of the saved leads: nothing that costs a key
    await routes.free_routes(*where, budget=routes.sweep_seconds())
    rows = await asyncio.to_thread(lambda: _sb().table("bulk_order_items").select("city:lead->>city").eq("order_id", order["id"])
                                   .limit(1000).execute().data or [])
    await _town_routes(order, [r.get("city") for r in rows], routes.sweep_seconds())  # in full: the first delivery only waited a short time for them
    if not free:
        await routes.paid_connectors(*where)
    more_towns = await routes.every_town_directory(*where)
    _, more = await routes.search_lanes(*where, **({"paid": False} if free else {}))
    if more or more_towns:
        await asyncio.to_thread(_next, order, "bulk.sweep", f"sweep:{int(time.time() * 1000)}", priority=-2, **({"free": True} if free else {}))
    return {"ok": True, "status": "running" if more else "done"}


def start_fill(order: dict) -> None:
    _update(order["id"], fill_at=_now(), fill_done=False)
    for lane in range(FILL_LANES):
        _next(order, "bulk.fill", f"fill:{lane}:{order['delivered']}:{int(time.time())}", lane=lane, priority=-1)


async def fill(payload: dict) -> dict:
    """Job ``bulk.fill``: read the websites of the next group of delivered leads, best first, then queue the next group."""
    from app.integrations.prod.deferred_enrichment import run as enrich
    order = await asyncio.to_thread(_load, str(payload["order_id"]))
    if not order or not order["fill_in"]:
        return {"ok": True, "status": "off"}
    lane = int(payload.get("lane") or 0)

    mine = [n for n in range(8) if n % FILL_LANES == lane]
    rows = await asyncio.to_thread(lambda: _sb().table("bulk_order_items").select("source_id,seq,lead_id").eq("order_id", order["id"])
                                   .eq("state", "delivered").is_("filled_at", "null").not_.is_("lead->>website", "null").in_("lane", mine)
                                   .order("seq").limit(FILL_GROUP).execute().data or [])
    if not rows:
        counts = (await asyncio.to_thread(lambda: _sb().rpc("leadx_bulk_receipt", {"p_order_id": order["id"]}).execute())).data
        if counts["filled_in"] >= counts["with_website"]:
            await asyncio.to_thread(_update, order["id"], fill_done=True)
            await asyncio.to_thread(_next, order, "bulk.ready", f"ready:{order['delivered']}")
        return {"ok": True, "status": "done"}
    got = await enrich({"tenant_id": order["tenant_id"], "lead_ids": [r["lead_id"] for r in rows]})
    await asyncio.to_thread(lambda: _sb().table("bulk_order_items").update({"filled_at": _now()})
                            .eq("order_id", order["id"]).in_("source_id", [r["source_id"] for r in rows]).execute())
    await asyncio.to_thread(_next, order, "bulk.out", f"out:fill:{rows[0]['seq']}:{rows[-1]['seq']}:{int(time.time())}", priority=-1,
                            lead_ids=[r["lead_id"] for r in rows])
    await asyncio.to_thread(_update, order["id"], fill_at=_now())
    await asyncio.to_thread(_next, order, "bulk.fill", f"fill:{lane}:after:{rows[-1]['seq']}:{int(time.time())}", lane=lane, priority=-1)
    return {"ok": True, "status": "running", **{k: got.get(k) for k in ("enriched", "failed", "reused")}}


@to_async
def watch(payload: dict | None = None) -> dict:
    """Every few minutes: go on with orders whose job was lost (queue outage, source down three times). Gives up after a day."""
    sb, now = _sb(), datetime.now(timezone.utc)
    quiet = (now - timedelta(minutes=15)).isoformat()
    stuck = sb.table("bulk_orders").select("*").in_("status", ["finding", "delivering"]).lt("updated_at", quiet).order("updated_at").limit(200).execute().data or []
    for order in stuck:
        if datetime.fromisoformat(order["created_at"].replace("Z", "+00:00")) < now - timedelta(days=1):
            _update(order["id"], status="failed", error="The source could not be read for a day. Press Resume to try again.")
        else:
            _update(order["id"])  # quiet again for 15 minutes
            _next(order, "bulk.run", f"run:watch:{int(time.time())}", priority=_priority(order))
    unread = (sb.table("bulk_orders").select("*").eq("fill_in", True).eq("fill_done", False).gt("delivered", 0)
              .in_("status", ["completed", "quota", "stopped"]).lt("fill_at", (now - timedelta(minutes=45)).isoformat()).limit(200).execute().data or [])
    for order in unread:
        start_fill(order)
    return {"ok": True, "restarted": len(stuck), "refilled": len(unread)}


TOPUP = 5  # trade and place pairs filled up each night


@to_async
def topup(payload: dict | None = None) -> dict:
    """Once a day: read the free sources again for what customers order most, so the next order finds it saved."""
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    orders = _sb().table("bulk_orders").select("*").gte("created_at", since).order("created_at", desc=True).limit(1000).execute().data or []
    where = lambda o: tuple(str(o.get(k) or "").lower() for k in ("vertical", "country", "region", "city"))
    newest: dict[tuple, dict] = {}
    for o in orders:
        newest.setdefault(where(o), o)
    wanted = Counter(where(o) for o in orders).most_common(TOPUP)
    for place_key, _ in wanted:
        _next(newest[place_key], "bulk.sweep", f"topup:{_now()[:10]}", priority=-3, free=True)
    return {"ok": True, "queued": len(wanted)}


# ---------------------------------------------------------------- used by the API
class OrderError(ValueError):
    pass


def create(tenant_id: str, *, key: str, created_by: Optional[str], **wanted: Any) -> dict:
    """Create the order once per key. The same key again returns the first order and queues nothing new."""
    from app.integrations.prod.open_data import taxonomy_terms
    sb = _sb()
    same = sb.table("bulk_orders").select("*").eq("tenant_id", tenant_id).eq("idempotency_key", key).limit(1).execute().data
    if same:
        order = same[0]
    else:
        if not taxonomy_terms(wanted["vertical"]):
            raise OrderError("Type an industry, for example dentist.")
        active = sb.table("bulk_orders").select("id").eq("tenant_id", tenant_id).in_("status", ["finding", "delivering"]).execute().data or []
        if len(active) >= MAX_ACTIVE:
            raise OrderError(f"You already have {MAX_ACTIVE} orders running. Wait for one to finish or stop it.")
        order = sb.table("bulk_orders").insert({"tenant_id": tenant_id, "idempotency_key": key, "created_by": created_by, **wanted}).execute().data[0]
    if order["status"] == "finding" and not order["scanned"]:
        _next(order, "bulk.run", "run:start", priority=_priority(order))  # also repairs an order whose job was never queued
    return order


def receipt(order: dict) -> dict:
    counts = _sb().rpc("leadx_bulk_receipt", {"p_order_id": order["id"]}).execute().data or {}
    adds_up = counts.get("found", 0) == sum(counts.get(k, 0) for k in ("delivered", "rejected", "already_yours", "waiting")) and counts.get("delivered") == order["delivered"]
    return {**{k: order[k] for k in ("id", "vertical", "country", "region", "city", "require_contact", "requested", "status", "fill_in", "fill_done", "error", "created_at", "list_ready_at")},
            "progress": order.get("progress") or {}, **counts, "adds_up": adds_up or order["status"] in {"finding", "delivering"}, "short_by": max(0, order["requested"] - order["delivered"])}


def get(tenant_id: str, order_id: str) -> Optional[dict]:
    rows = _sb().table("bulk_orders").select("*").eq("id", order_id).eq("tenant_id", tenant_id).limit(1).execute().data or []
    return rows[0] if rows else None


def change(order: dict, action: str) -> dict:
    """stop: deliver no more. resume: go on after a stop, a new plan or a new month. fill_on / fill_off: website reading.
    send: send the delivered leads to the connected CRM or webhook again (those already there are skipped)."""
    from app.integrations.prod import order_delivery
    if action == "stop":
        _sb().table("bulk_orders").update({"status": "stopped"}).eq("id", order["id"]).in_("status", ["finding", "delivering", "quota"]).execute()
        _next(order, "bulk.run", f"run:stop:{int(time.time())}", priority=_priority(order))  # starts website reading for what was delivered
    elif action == "resume" and order["status"] in {"stopped", "quota", "failed"}:
        _update(order["id"], status="delivering", error=None)
        _next(order, "bulk.run", f"run:resume:{order['delivered']}:{int(time.time())}", priority=_priority(order))
    elif action == "send" and order["delivered"]:
        order_delivery.send_all(order)
    elif action == "fill_off":
        _update(order["id"], fill_in=False)
        if order["delivered"]:  # the leads that were waiting for their website go out as they are
            order_delivery.send_all(order)
    elif action == "fill_on":
        _update(order["id"], fill_in=True)
        if order["delivered"] and not order["fill_in"]:
            start_fill(order)
    return _load(order["id"]) or order
