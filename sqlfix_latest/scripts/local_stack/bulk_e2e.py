"""Bulk orders against a real Postgres with a fixed list of businesses (no network). Run inside stack.sh, or with SUPABASE_URL set.

Proves: states add up, a killed worker loses and repeats nothing, one key is one order, quota stops at the exact number,
opted-out and owned businesses are never delivered, the export has exactly the delivered rows, a small order is not blocked by a big one.
  python scripts/local_stack/bulk_e2e.py [size]
"""
import asyncio
import csv
import io
import os
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import fake_serper  # noqa: E402
from app.integrations.prod import bulk_orders as bo  # noqa: E402
from app.integrations.prod import open_data  # noqa: E402

SIZE = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 50_000
SOURCE = SIZE * 2


def business(n: int) -> dict:
    m = n - 1 if n % 20 == 19 else n   # every 20th business is a second record of the one before it
    return {"id": f"biz-{n}", "name": f"Practice {m}", "confidence": 0.9, "phone": f"+1{212 + m // 10_000_000}{2000000 + m}", "website": None if n % 5 == 0 else f"https://practice{m}.com/",
            "email": f"info@practice{m}.com" if n % 3 == 0 and n % 5 else None, "socials": [], "street": f"{m} Main St", "city": f"City {m % 300}", "region": "US-TX", "postcode": "75001", "category": "dentist"}


async def fake_source(vertical, country, region=None, city=None, contact="any", *, offset=0, limit=1000):
    if region == "WA":  # no map data there, so the order comes from a register
        return []
    return [business(n) for n in range(offset, min(offset + limit, SOURCE))]


async def fake_registers(vertical, country, region=None, city=None):
    return [{"id": f"r{n}", "source": "wa_contractors", "source_url": "https://data.wa.gov/d/m8qx-ubtq", "name": f"Register Practice {n}",
             "phone": f"+1509624{n:04d}", "owner_name": f"Alex Owner{n}", "region": "WA", "city": "Spokane"} for n in range(3)]


async def fake_sub_places(industry, country, region=None, city=None):  # the real list comes from the map data
    return [], [("Spokane", "99201")]


bo.country_places, bo.register_places, open_data.sub_places = fake_source, fake_registers, fake_sub_places
os.environ["LEADX_FREE_SOURCES"] = "none"  # the other free routes would read the real internet

if sys.argv[1:] == ["worker"]:
    SOURCE = int(os.environ["BULK_SOURCE"])
    sys.argv = ["worker", "--concurrency", "2"]
    from app import worker
    getattr(worker, "main")()
    sys.exit()

if "127.0.0.1" not in os.environ.get("SUPABASE_URL", ""):
    raise SystemExit("local test database only")
sb = bo._sb()


def tenant(limit: int) -> str:
    tid = str(uuid.uuid4())
    sb.table("tenants").insert({"id": tid, "name": "Bulk test", "slug": tid, "leads_per_month_limit": 7, "list_leads_per_month_limit": limit}).execute()
    return tid


def worker() -> subprocess.Popen:
    maps = {"SERPER_BASE_URL": f"http://127.0.0.1:{SERPER_PORT}", "SERPER_API_KEY": "local-fake"}
    return subprocess.Popen([sys.executable, __file__, "worker"], env={**os.environ, **maps, "BULK_SOURCE": str(SOURCE), "WORKER_INTERNAL_CRON": "false", "LEADX_BULK_FILL_LANES": "1"},
                            stdout=open("/tmp/bulk_worker.log", "a"), stderr=subprocess.STDOUT)


def order(tid: str, n: int, key: str, **kw) -> dict:
    return bo.create(tid, key=key, created_by="test", vertical="dentist", country="US", region="TX", city=None, require_contact="any", requested=n, fill_in=False, **kw)


def wait(o: dict, until, seconds: int = 420) -> dict:
    end = time.time() + seconds
    while time.time() < end:
        row = bo._load(o["id"])
        if until(row):
            return row
        time.sleep(0.5)
    raise SystemExit(f"timed out: {row}")


def count(table: str, **eq) -> int:
    q = sb.table(table).select("id", count="exact").limit(1)
    for k, v in eq.items():
        q = q.eq(k, v)
    return q.execute().count


async def export(tid: str, oid: str) -> list[dict]:
    from app.api.prod.bulk_orders_api import _csv
    text = "".join([part async for part in _csv(tid, p_order_id=oid)])
    return list(csv.DictReader(io.StringIO(text)))


def main() -> None:
    global SERPER_PORT
    SERPER_PORT = fake_serper.serve()
    big, small = tenant(SIZE * 2), tenant(1000)
    # n % 100 == 7: opted out everywhere. 11: on this customer's block list. 13: already in the CRM.
    rows = [bo.to_lead(business(n), "dentist", "US") for n in range(SOURCE)]
    out = [x for n, x in enumerate(rows) if n % 100 == 7]
    block = [x for n, x in enumerate(rows) if n % 100 == 11]
    own = [x for n, x in enumerate(rows) if n % 100 == 13]
    sb.table("global_opt_out").delete().like("phone_normalized", "212%").execute()  # left by an earlier run
    sb.table("global_discovery_coverage").delete().eq("vertical_key", "dentist").execute()  # or Maps would be skipped as just searched
    for pattern in ("Practice %", "Register Practice %", "Maps Practice %"):  # saved businesses of an earlier run would be sold already
        sb.table("leads_global").delete().like("name", pattern).execute()
    for i in range(0, len(out), 1000):
        sb.table("global_opt_out").insert([{"phone_normalized": x["phone_normalized"]} for x in out[i:i + 1000]]).execute()
        sb.table("suppression_list").insert([{"tenant_id": big, "domain": x["website_domain"]} for x in block[i:i + 1000] if x["website_domain"]]).execute()
        sb.table("companies").insert([{"tenant_id": big, "name": x["name"], "phone": x["phone_e164"], "status": "customer"} for x in own[i:i + 1000]]).execute()

    w, start = worker(), time.time()
    try:
        o = order(big, SIZE, "same-key-1")
        assert order(big, SIZE, "same-key-1")["id"] == o["id"], "one key made two orders"
        wait(o, lambda r: r["delivered"] > SIZE * 0.2)
        t = time.time()
        s = order(small, 50, "small-order")
        wait(s, lambda r: r["status"] == "completed", 120)
        print(f"small order beside the big one: {time.time() - t:.1f}s")
        wait(o, lambda r: r["delivered"] > SIZE * 0.5)
        w.send_signal(signal.SIGKILL); w.wait()
        print("worker killed at", bo._load(o["id"])["delivered"])
        sb.table("bulk_orders").update({"updated_at": (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()}).eq("id", o["id"]).execute()
        w = worker()
        asyncio.run(bo.watch())
        o = wait(o, lambda r: r["status"] == "completed")
        print(f"{SIZE} leads ready in {time.time() - start:.0f}s including the kill and restart")

        r = bo.receipt(o)
        print({k: r[k] for k in ("found", "delivered", "rejected", "already_yours", "waiting", "reasons", "adds_up")})
        assert r["adds_up"] and r["delivered"] == SIZE == count("lead_assignments", tenant_id=big)
        assert {"opted_out", "on_your_block_list", "duplicate"} <= set(r["reasons"]) and r["already_yours"] > 0
        used = sb.table("usage_log").select("list_delivered,leads_delivered").eq("tenant_id", big).execute().data[0]
        assert used == {"list_delivered": SIZE, "leads_delivered": 0}, f"charged {used}"   # list leads never touch the verified quota
        file = asyncio.run(export(big, o["id"]))
        phones = {x["phone"] for x in file}
        assert len(file) == SIZE == len(phones), f"export {len(file)} rows, {len(phones)} businesses"
        assert not phones & {x["phone_e164"] for x in [*out, *own]}, "delivered an opted-out or owned business"
        assert not {x["website"] for x in file if x["website"]} & {x["website"] for x in block}, "delivered a blocked business"
        assert count("contacts", tenant_id=big) == SIZE and count("lead_assignments", tenant_id=big, crm_status="saved") == SIZE

        # A business sold in the last 14 days is not sold again, so the big customer's purchases are moved 20 days back.
        sb.table("lead_assignments").update({"delivered_at": (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()}).eq("tenant_id", big).execute()
        q = order(small, 2000, "over-quota")
        q = wait(q, lambda r: r["status"] == "quota", 120)
        assert q["delivered"] == 950, q["delivered"]                 # 1,000 a month, 50 used above
        assert bo.receipt(q)["waiting"] > 0
        sb.table("tenants").update({"list_leads_per_month_limit": 100000}).eq("id", small).execute()
        bo.change(q, "resume")
        q = wait(q, lambda r: r["status"] == "completed", 120)
        r = bo.receipt(q)
        assert q["delivered"] == 2000 and r["adds_up"] and r["already_yours"] < 50, r  # what this customer already has comes last
        every = wait(order(small, SOURCE, "all-the-rest"), lambda r: r["status"] == "completed", 120)
        r = bo.receipt(every)
        assert r["adds_up"] and r["waiting"] == 0 and r["short_by"] > 0 and r["already_yours"] >= 2050 and count("lead_assignments", tenant_id=small) == 2050 + every["delivered"], r
        print("quota stop and resume: ok")

        # the register's three were also handed out with the last TX order
        sb.table("lead_assignments").update({"delivered_at": (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()}).eq("tenant_id", small).execute()
        g = bo.create(tenant(10), key="register", created_by="test", vertical="dentist", country="US", region="WA", city=None, require_contact="phone", requested=3, fill_in=False)
        assert wait(g, lambda r: r["status"] == "completed", 120)["delivered"] == 3
        ids = [a["lead_id"] for a in sb.table("lead_assignments").select("lead_id").eq("tenant_id", g["tenant_id"]).execute().data]
        owners = {e["owner_name"] for e in sb.table("enrichment").select("owner_name").in_("lead_id", ids).execute().data}
        assert owners == {f"Alex Owner{n}" for n in range(3)}, owners
        print("register top-up with owner names: ok")

        b = wait(order(tenant(100), 100, "from-bank"), lambda r: r["status"] == "completed", 120)
        assert b["delivered"] == 100 and b["scanned"] == 0, b  # saved businesses were enough: no source was read
        print("saved businesses first: ok")

        sb.table("lead_assignments").update({"delivered_at": (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()}).eq("tenant_id", g["tenant_id"]).execute()
        t = tenant(100)
        m = wait(bo.create(t, key="maps", created_by="test", vertical="dentist", country="US", region="WA", city=None, require_contact="phone", requested=20, fill_in=False),
                 lambda r: r["status"] == "completed", 120)
        assert m["delivered"] == 20 and fake_serper.CALLS, (bo.receipt(m), fake_serper.CALLS)  # the register has 3, Maps gives the rest
        saved = sb.table("leads_global").select("id").like("name", "Maps Practice %").execute().data
        assert len(saved) >= 17, len(saved)
        print(f"Maps top-up after free sources: ok ({len(fake_serper.CALLS)} calls)")
    finally:
        w.kill()
    print("ALL PASSED")


main()
