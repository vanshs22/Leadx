"""Real lead quality, measured on real sources. Run inside stack.sh with its worker (no PLACES_FIXTURE):

  WITH_WORKER=1 bash scripts/local_stack/stack.sh python scripts/local_stack/quality_check.py OUT_DIR [leads_per_order]

Writes OUT_DIR/summary.json plus one CSV and one checked sample per order. These hold real business data: never commit them.
"""
import asyncio
import csv
import io
import json
import os
import random
import re
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from app.integrations.prod import bulk_orders as bo  # noqa: E402
from app.integrations.prod.directory_discovery import _robots_ok  # noqa: E402
from app.integrations.prod.net_safety import safe_get  # noqa: E402

SEARCHES = [("hvac", "US", "NY", "New York"), ("plumber", "US", "TX", "Houston"), ("roofing", "US", "FL", "Miami"), ("dentist", "GB", None, "Manchester")]
SAMPLE = int(os.getenv("QUALITY_SAMPLE", "25"))
_WEAK = {"the", "and", "inc", "llc", "ltd", "dental", "dentist", "dentistry", "plumbing", "restaurant", "clinic", "practice", "company"}


def digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def words(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]{3,}", (value or "").lower())


async def check_site(row: dict) -> str:
    """match / no_match / gone / unchecked: <why>. Only what the business's own front page and contact page say.
    A site that refuses automated readers, or builds its page in the browser, stays unchecked."""
    site = row.get("website") or ""
    if not site:
        return "unchecked: no website"
    pages = []
    for url in (site, site.rstrip("/") + "/contact"):
        if not await _robots_ok(url, url.split("/")[2] if "//" in url else url):
            continue
        response, error = await safe_get(url, timeout=20.0, max_bytes=1_500_000)
        if response is not None and response.status_code == 200:
            pages.append(response.text.lower())
        elif not pages and (error == "blocked:dns_failure" or (response is not None and response.status_code in (404, 410))):
            return "gone"
    if not pages:
        return "unchecked: page not readable"
    text = " ".join(pages)
    name = [w for w in words(row["company"]) if w not in _WEAK] or words(row["company"])
    named = bool(name) and sum(w in text for w in name) * 2 >= len(name)
    phone = digits(row.get("phone"))[-9:]
    placed = (len(phone) == 9 and phone in digits(text)) or bool(row.get("city") and row["city"].lower() in text)
    if named and placed:
        return "match"
    return "no_match" if len(text) > 20_000 else "unchecked: page needs a browser"


def measure(rows: list[dict]) -> dict:
    n = len(rows) or 1
    share = lambda key: round(100 * sum(1 for r in rows if (r.get(key) or "").strip()) / n, 1)  # noqa: E731
    seen_phone, seen_place, dup = set(), set(), 0
    for r in rows:
        phone = digits(r.get("phone"))
        place = (tuple(words(r["company"])), tuple(words(r.get("address")))) if r.get("address") else None
        dup += bool((phone and phone in seen_phone) or (place and place in seen_place))
        seen_phone.add(phone)
        seen_place.add(place)
    sources: dict = {}
    for r in rows:
        sources[r.get("source") or "?"] = sources.get(r.get("source") or "?", 0) + 1
    return {"delivered": len(rows), "phone_pct": share("phone"), "email_pct": share("email"), "website_pct": share("website"),
            "person_pct": share("owner"), "duplicate_pct": round(100 * dup / n, 2), "sources": sources}


async def export(tenant_id: str, order_id: str) -> str:
    from app.api.prod.bulk_orders_api import _csv
    return "".join([part async for part in _csv(tenant_id, p_order_id=order_id)])


async def main(out: str, size: int) -> None:
    if "127.0.0.1" not in os.environ.get("SUPABASE_URL", ""):
        raise SystemExit("local test database only")
    os.makedirs(out, exist_ok=True)
    sb, orders, started = bo._sb(), [], time.time()
    for vertical, country, region, city in SEARCHES:
        tid = str(uuid.uuid4())
        sb.table("tenants").insert({"id": tid, "name": "Quality check", "slug": tid, "leads_per_month_limit": size,
                                    "list_leads_per_month_limit": size}).execute()
        order = bo.create(tid, key=f"quality-{tid}", created_by="quality-check", vertical=vertical, country=country, region=region,
                          city=city, require_contact="any", requested=size, fill_in=True)
        orders.append({"label": " ".join(x for x in (vertical, city, region, country) if x), "tenant": tid, "id": order["id"]})

    limit = started + int(os.getenv("QUALITY_SECONDS", "3000"))
    while time.time() < limit:
        for o in orders:
            row = bo._load(o["id"])
            done = row["status"] in {"completed", "quota", "stopped", "failed"}
            if done:
                o.setdefault("delivered_seconds", round(time.time() - started))
            if done and (row["fill_done"] or not row["delivered"]):
                o.setdefault("filled_seconds", round(time.time() - started))
        if all("filled_seconds" in o for o in orders):
            break
        time.sleep(3)

    summary = []
    for i, o in enumerate(orders):
        row = bo._load(o["id"])
        text = await export(o["tenant"], o["id"])
        with open(f"{out}/order{i}.csv", "w") as handle:
            handle.write(text)
        rows = list(csv.DictReader(io.StringIO(text)))
        pool, sample, verdicts = random.Random(i).sample(rows, len(rows)), [], []
        while pool and sum(not v.startswith("unchecked") for v in verdicts) < SAMPLE and len(sample) < SAMPLE * 4:
            batch, pool = pool[:SAMPLE], pool[SAMPLE:]
            sample += batch
            verdicts += await asyncio.gather(*(check_site(r) for r in batch))
        with open(f"{out}/sample{i}.json", "w") as handle:
            json.dump([{**{k: r.get(k) for k in ("company", "owner", "phone", "email", "website", "address", "city", "source")}, "verdict": v}
                       for r, v in zip(sample, verdicts)], handle, indent=1)
        counts = {v: verdicts.count(v) for v in sorted(set(verdicts))}
        summary.append({"order": o["label"], "asked": size, "status": row["status"], **measure(rows), "seconds_to_deliver": o.get("delivered_seconds"),
                        "seconds_to_fill": o.get("filled_seconds"), "sample": counts})
        print(json.dumps(summary[-1]), flush=True)
    with open(f"{out}/summary.json", "w") as handle:
        json.dump(summary, handle, indent=1)


if __name__ == "__main__":
    assert measure([{"company": "A", "phone": "1", "address": "x"}, {"company": "B", "phone": "1", "address": "y"}])["duplicate_pct"] == 50.0
    asyncio.run(main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 200))
