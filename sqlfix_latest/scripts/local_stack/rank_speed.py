"""Putting the least-sold businesses first must stay fast for the largest order. Run: WITH_WORKER=0 stack.sh python scripts/local_stack/rank_speed.py"""
import os
import subprocess
import time

from e2e_lib import seed_tenant

ORDER = "00000000-0000-0000-0000-000000000001"


def sql(q):
    return subprocess.run(["psql", "-h", "127.0.0.1", "-p", os.environ["PGPORT"], "-U", "postgres", "-d", "leadx_e2e", "-v", "ON_ERROR_STOP=1", "-Atc", q], capture_output=True, text=True, check=True, timeout=60).stdout.strip()


t = seed_tenant("Rank speed")["tenant_id"]
sql(f"""insert into leads_global (name, fingerprint, phone_normalized, city, category) select 'x'||i, 'fp'||i, (5120000000+i)::text, 'Austin', 'dentist' from generate_series(1, 67000) i;
insert into bulk_orders (id, tenant_id, vertical, country, requested, status, idempotency_key) values ('{ORDER}', '{t}', 'dentist', 'US', 50000, 'finding', 'k');
insert into bulk_order_items (order_id, source_id, seq, lead, state) select '{ORDER}', 's'||i, i, jsonb_build_object('fingerprint', 'fp'||i, 'phone_normalized', (5120000000+i)::text), 'waiting' from generate_series(1, 67000) i;
insert into lead_assignments (tenant_id, lead_id, vertical, assignment_idempotency_key) select '{t}', id, 'dentist', 'bulk:seed:' || id from leads_global order by substr(fingerprint, 3)::int limit 30000;""")  # past list deliveries: the one-by-one resale check is not what is timed here
start = time.time()
sql(f"select leadx_rank_order('{ORDER}')")
took = time.time() - start
assert sql(f"select min(seq), max(seq), count(distinct seq) from bulk_order_items where order_id = '{ORDER}'") == "1|67000|67000"
assert sql(f"select seq from bulk_order_items where order_id = '{ORDER}' and source_id in ('s30001', 's1') order by seq") == "1\n37001"
assert took < 10, f"{took:.1f}s"
print(f"67,000 businesses ranked in {took:.1f}s\nALL PASSED")
