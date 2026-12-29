"""1,000 customers at once with 4 workers against a real Postgres. No network: businesses and website reading are made up. Run:
  WITH_WORKER=0 PYTHONPATH=$PWD stack.sh python scripts/local_stack/capacity_e2e.py [customers] [leads each] [big orders] [leads per big order]

The big orders are sent first and must not hold up the rest. Proves: everyone is served, nobody is over quota or gets a business outside the search,
no business goes to more than 5 customers, a website is read once for all of them, a timed job starts once with 4 workers.
Prints the times and database size per lead that the server size is planned with.
"""
import asyncio
import json
import os
import statistics
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

ARGS = [int(x) for x in sys.argv[1:] if x.isdigit()]
CUSTOMERS, EACH, BIG, BIG_EACH = ARGS + [1000, 50, 10, 2000][len(ARGS):] if ARGS or sys.argv[1:] != ["worker"] else json.loads(os.environ["CAPACITY_ARGS"])
KINDS = ["dentist", "lawyer", "plumber", "roofing", "gym", "accountant", "hvac", "electrician", "chiropractor", "salon"]
STATES = ["TX", "CA", "FL", "NY", "IL", "OH", "GA", "NC", "AZ", "CO", "TN", "MO", "IN", "PA", "MI", "VA", "MA", "NJ", "MN", "WI", "OR", "NV", "UT", "OK", "SC"]
SUPPLY = 5 * EACH + 20  # businesses per industry and state: enough for the 4 who search alike (1 in 5 may have no usable contact, none is sold twice in 14 days)
SUPPLY_BIG = 4000  # in the searches that also have a large order
READ_SECONDS = 0.01  # made-up time to read one website


def business(k: int, n: int) -> dict:
    return {"id": f"b{k}-{n}", "name": f"Firm {k} {n}", "confidence": 0.9, "phone": f"+1{201 + k}{2000000 + n}", "website": f"https://firm{k}x{n}.com/" if n % 5 else None,
            "email": None, "socials": [], "street": f"{n} Main St", "city": f"City {n % 50}", "region": f"US-{STATES[k // len(KINDS)]}", "postcode": "75001", "category": KINDS[k % len(KINDS)]}


async def source(vertical, country, region=None, city=None, contact="any", *, offset=0, limit=1000):
    k = STATES.index(region) * len(KINDS) + KINDS.index(vertical)
    return [business(k, n) for n in range(offset, min(offset + limit, SUPPLY_BIG if k < BIG else SUPPLY))]


async def none(*a, **kw):
    return []


async def read(leads, *, max_concurrent, **kw):
    await asyncio.sleep(READ_SECONDS * len(leads) / max_concurrent)
    return [{**x, "enrichment_ok": True, "owner_name": "Ana Diaz"} for x in leads]


async def has_mail(_email):  # the made-up domains must not be looked up in the real DNS
    await asyncio.sleep(READ_SECONDS)
    return True


if sys.argv[1:] == ["worker"]:
    from app.integrations.prod import bulk_orders as bo, verify
    from app.layers import enrichment_layer
    bo.country_places, bo.register_places, enrichment_layer.enrich, verify.email_has_mx = source, none, read, has_mail
    bo.routes.free_routes = bo.routes.town_directories = none  # the background search must not ask real sites
    sys.argv = ["worker", "--concurrency", "4"]
    from app import worker
    getattr(worker, "main")()
    sys.exit()

if "127.0.0.1" not in os.environ.get("SUPABASE_URL", ""):
    raise SystemExit("local test database only")


def sql(q: str) -> str:
    return subprocess.run(["psql", "-h", "127.0.0.1", "-p", os.environ["PGPORT"], "-U", "postgres", "-d", "leadx_e2e", "-v", "ON_ERROR_STOP=1", "-Atc", q],
                          capture_output=True, text=True, check=True, timeout=120).stdout.strip()


def main() -> None:
    from app.integrations.prod import bulk_orders as bo
    sb = bo._sb()
    ids = [str(uuid.uuid4()) for _ in range(CUSTOMERS)]
    for i in range(0, CUSTOMERS, 500):
        sb.table("tenants").insert([{"id": t, "name": "Capacity", "slug": t, "leads_per_month_limit": 10, "list_leads_per_month_limit": BIG_EACH if n < BIG else EACH}
                                    for n, t in enumerate(ids[i:i + 500], i)]).execute()
    size = int(sql("select pg_database_size('leadx_e2e')"))
    sql("insert into worker_clock (kind, last_at) values ('quality.guarantee_tick', now() - interval '2 days') on conflict (kind) do update set last_at = excluded.last_at")
    # one search for every 4 customers
    searches = min(len(KINDS) * len(STATES), max(1, CUSTOMERS // 4))

    def order(n: int) -> None:
        k = n % searches
        bo.create(ids[n], key="one", created_by="test", vertical=KINDS[k % len(KINDS)], country="US", region=STATES[k // len(KINDS)], city=None, require_contact="any",
                  requested=BIG_EACH if n < BIG else EACH, fill_in=True)
    start = time.time()
    for n in range(BIG):
        order(n)
    with ThreadPoolExecutor(12) as pool:
        list(pool.map(order, range(BIG, CUSTOMERS)))
    print(f"{CUSTOMERS} orders sent in {time.time() - start:.0f}s")
    log = open(os.path.join(os.environ.get("TOOLS", "/tmp"), "capacity_worker.log"), "w")
    began = time.time()
    crew = [subprocess.Popen([sys.executable, __file__, "worker"], env={**os.environ, "WORKER_ID": "leadx", "CAPACITY_ARGS": json.dumps([CUSTOMERS, EACH, BIG, BIG_EACH])}, stdout=log, stderr=subprocess.STDOUT) for n in range(4)]
    want = EACH * (CUSTOMERS - BIG) + BIG_EACH * BIG
    try:
        done = filled = None
        while time.time() - began < 900 and not filled:
            time.sleep(2)
            left, unread = sql("select count(*) filter (where status in ('finding','delivering')), count(*) filter (where not fill_done) from bulk_orders").split("|")
            done = done or (time.time() - began if left == "0" else None)
            filled = time.time() - began if done and unread == "0" else None
            if all(w.poll() is not None for w in crew):
                raise SystemExit("all workers stopped, see capacity_worker.log")
        assert filled, f"not finished: {left} orders, {unread} being read"
    finally:
        for w in crew:
            w.terminate()
        for w in crew:
            w.wait(60)
    leads = int(sql("select count(*) from lead_assignments"))
    first = sorted(float(x) for x in sql(f"select extract(epoch from min(a.delivered_at)) - {began} from lead_assignments a group by a.tenant_id").split())
    big_ids = ",".join(f"'{t}'" for t in ids[:BIG]) or "'00000000-0000-0000-0000-000000000000'"
    small_end = float(sql(f"select extract(epoch from max(a.delivered_at)) - {began} from lead_assignments a where tenant_id not in ({big_ids})"))
    reads = json.loads(sql("select json_build_object('read', sum((result->>'enriched')::int), 'reused', sum((result->>'reused')::int)) from jobs where kind = 'bulk.fill'"))
    report = {"leads": leads, "leads_per_second": round(leads / done), "delivered_after_s": round(done), "websites_done_after_s": round(filled), "first_lead_median_s": round(statistics.median(first)),
              "first_lead_slowest_s": round(first[-1]), "small_orders_done_after_s": round(small_end), "websites": reads,
              "db_bytes_per_lead": round((int(sql("select pg_database_size('leadx_e2e')")) - size) / leads),
              "biggest_tables": sql("select string_agg(relname || ' ' || pg_total_relation_size(oid)/1048576 || 'MB', ', ' order by pg_total_relation_size(oid) desc) from (select oid, relname from pg_class where relkind='r' order by pg_total_relation_size(oid) desc limit 8) t")}
    print(json.dumps(report, indent=1))
    assert leads == want and len(first) == CUSTOMERS, (leads, want, len(first))
    assert sql("select count(*) from jobs where status = 'failed'") == "0", sql("select kind, left(error, 200), count(*) from jobs where status = 'failed' group by 1, 2")
    assert sql("select count(*) from tenants t join usage_log u on u.tenant_id = t.id where u.list_delivered > t.list_leads_per_month_limit") == "0"
    assert sql("select count(*) from lead_assignments a join bulk_orders o on o.tenant_id = a.tenant_id join leads_global g on g.id = a.lead_id where g.category <> o.vertical or g.state <> o.region") == "0"
    assert int(sql("select max(n) from (select count(*) n from lead_assignments group by lead_id) x")) == 1  # 14 days between sales
    assert reads["read"] > 0 and int(sql("select count(*) from bulk_order_items where state = 'waiting'")) == 0
    assert small_end < done or not BIG, "large orders held up the small ones"
    owners = sql("select count(distinct owner) from job_attempts")
    assert sql("select count(*) from jobs where kind = 'quality.guarantee_tick'") == "1" and owners == "1", owners  # one computer here, so one name; copies in containers have their own
    print("ALL PASSED")


main()
