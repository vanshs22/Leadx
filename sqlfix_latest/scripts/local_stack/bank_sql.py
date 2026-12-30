"""Reuse rules and lead bank in the database. Run: WITH_WORKER=0 stack.sh python scripts/local_stack/bank_sql.py"""
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

from e2e_lib import seed_tenant


def sql(q):
    r = subprocess.run(["psql", "-h", "127.0.0.1", "-p", os.environ["PGPORT"], "-U", "postgres", "-d", "leadx_e2e", "-v", "ON_ERROR_STOP=1", "-qAtc", q], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def customer(offer):
    t = seed_tenant("Bank")["tenant_id"]
    sql(f"update tenants set list_leads_per_month_limit = 1000 where id = '{t}'")
    return t, offer


def order(who, n, leads=(), city="Bankville"):
    """One order: the given new businesses (or the bank), delivered and tidied."""
    t, offer = who
    oid = sql(f"insert into bulk_orders (tenant_id, vertical, country, city, requested, status, source_done, idempotency_key, offer_category) values ('{t}', 'florist', 'US', '{city}', {n}, 'delivering', true, gen_random_uuid(), '{offer}') returning id")
    for i, x in enumerate(leads):
        lead = {"name": x, "fingerprint": f"fp-{x}", "phone_normalized": "5125550100" if x.startswith("Twin") else f"51255501{10 + i}", "city": city, "category": "florist", "source": "overture", "score": 50, "tier": "B", "raw_data": {"country": "US"}}
        sql(f"insert into bulk_order_items (order_id, source_id, seq, lead) values ('{oid}', '{x}', {i}, '{json.dumps(lead)}')")
    if not leads:
        sql(f"select leadx_bulk_from_bank('{oid}', {n})")
    return oid


def deliver(oid):
    sql(f"select leadx_bulk_deliver('{oid}'); select leadx_bulk_tidy('{oid}')")
    return int(sql(f"select delivered from bulk_orders where id = '{oid}'"))


def age(days):
    sql(f"update lead_assignments set delivered_at = delivered_at - interval '{days} days' where vertical = 'florist'")


assert sql("select max_customers_per_lead from leadx_limits") == "12"
assert deliver(order(customer("pos"), 1, ["Rose", "Twin A", "Twin B"])) == 1
assert sql("select count(*), count(phone_normalized) from leads_global where city = 'Bankville'") == "3|2", "surplus saved, one phone does not merge two names"
ROSE = "(select id from leads_global where name = 'Rose')"
sql("update leads_global set business_status = 'TEMPORARILY_CLOSED' where name = 'Twin A'; insert into global_opt_out (fingerprint) values ('fp-Twin B')")
assert deliver(order(customer("cream"), 1)) == 0, "sold today, closed and opted out are never sold"
again = customer("pos")
stale = order(again, 1, ["Rose"])
assert deliver(stale) == 0 and sql(f"select reason from bulk_order_items where order_id = '{stale}'") == "sold_recently"
age(15)
assert deliver(order(again, 1)) == 1 and deliver(order(again, 1)) == 0, "after the gap once, and never twice to one customer"
age(15)
two = [order(customer("pos"), 1) for _ in range(2)]
with ThreadPoolExecutor(2) as pool:
    assert sorted(pool.map(deliver, two)) == [0, 1], "two buyers at once: one sale"
age(15)
assert sql(f"select leadx_lead_reuse_ok({ROSE}, gen_random_uuid(), ' POS ')") == "category_limit"
assert sql(f"select leadx_lead_reuse_ok({ROSE}, gen_random_uuid(), 'cream')") == "window_limit"
age(90)
assert sql(f"select leadx_lead_reuse_ok({ROSE}, gen_random_uuid(), 'pos')") == "category_limit"
assert deliver(order(customer("cream"), 1)) == 1, "another kind of seller gets it"
other = customer("seo")[0]
r = subprocess.run(["psql", "-h", "127.0.0.1", "-p", os.environ["PGPORT"], "-U", "postgres", "-d", "leadx_e2e", "-c", f"insert into lead_assignments (lead_id, tenant_id, vertical, assignment_idempotency_key) values ({ROSE}, '{other}', 'florist', 'run:1')"], capture_output=True, text=True)
assert "leadx_reuse:sold_recently" in r.stderr, "the verified path is checked at the insert"
age(15)
sql(f"update lead_assignments set exclusive_until = now() + interval '9 days' where lead_id = {ROSE} and offer_category = 'cream'")
assert sql(f"select leadx_lead_reuse_ok({ROSE}, gen_random_uuid(), 'cream')") == "held_exclusively"
assert sql(f"select coalesce(leadx_lead_reuse_ok({ROSE}, gen_random_uuid(), 'seo'), 'ok')") == "ok"
# An expired sale still counts, and saving again what a customer already has is not a new sale.
sql(f"update lead_assignments set status = 'expired', exclusive_until = null where lead_id = {ROSE}")
assert sql(f"select leadx_lead_reuse_ok({ROSE}, gen_random_uuid(), 'pos')") == "category_limit"
sql(f"insert into lead_assignments (lead_id, tenant_id, vertical, status) select lead_id, tenant_id, vertical, 'new' from lead_assignments where lead_id = {ROSE} limit 1 on conflict (lead_id, tenant_id) do update set status = excluded.status")
assert sql("select saved, sellable_now from leadx_bank_stats where city = 'Bankville'") == "3|1"
# A lead saved under a sub-area and another spelling of the trade is shared with a city order.
sql("insert into leads_global (fingerprint, name, name_normalized, city, state, category, phone_normalized, raw_data) values ('fp-bk', 'Brooklyn Pipe', 'brooklyn pipe', 'Brooklyn', 'NY', 'plumbing', '7185550100', '{\"country\": \"US\"}')")
t = customer("pos")[0]
oid = sql(f"insert into bulk_orders (tenant_id, vertical, country, region, city, requested, status, idempotency_key, offer_category) values ('{t}', 'plumber', 'US', 'NY', 'New York', 5, 'finding', gen_random_uuid(), 'pos') returning id")
assert sql(f"select leadx_bulk_from_bank('{oid}', 5)") == "0", "exact words only without the lists"
assert sql(f"select leadx_bulk_from_bank('{oid}', 5, array['plumber', 'plumbing'], array['new york', 'brooklyn'])") == "1"
print("ALL PASSED")
