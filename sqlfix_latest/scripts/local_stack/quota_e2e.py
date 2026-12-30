"""The quota rules against a real Postgres. Run inside stack.sh.

Proves: two quotas do not touch each other, parallel requests never pass the limit, a request is counted once and gives back the rest,
an agency and its clients together never pass the agency's limit, and a bad lead is credited once and only up to the monthly cap, and "exclusivity not set" means shared.
"""
import os
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import psycopg2

if "127.0.0.1" not in os.environ.get("SUPABASE_URL", ""):
    raise SystemExit("local test database only")
KEY = os.environ["SUPABASE_SERVICE_KEY"]
http = httpx.Client(base_url=os.environ["SUPABASE_URL"] + "/rest/v1/", headers={"apikey": KEY, "Authorization": f"Bearer {KEY}", "Prefer": "return=representation"}, timeout=60)


def rpc(name, **params):
    r = http.post(f"rpc/{name}", json=params)
    assert r.status_code < 300, (name, r.status_code, r.text)
    return r.json() if r.text else None


def add(table, **row):
    r = http.post(table, json=row)
    assert r.status_code < 300, (table, r.text)
    return r.json()[0]


def tenant(verified, listed, **more):
    tid = str(uuid.uuid4())
    add("tenants", id=tid, name="Quota test", slug=tid, leads_per_month_limit=verified, list_leads_per_month_limit=listed, **more)
    return tid


def quota(tid): return rpc("leadx_quota", p_tenant_id=tid)
def left(tid, kind="verified"): return quota(tid)[kind]["left"]


def request(tid, size):
    """A discovery request with its reservation, as the API makes it."""
    rid, res = str(uuid.uuid4()), str(uuid.uuid4())
    add("discovery_requests", id=rid, tenant_id=tid, vertical="dentist", requested_leads=size, status="pending_approval", reservation_id=res, settlement_key=f"k:{rid}")
    return rid, res, rpc("leadx_reserve_discovery_quota", p_reservation_id=res, p_tenant_id=tid, p_request_id=rid, p_requested=size, p_settlement_key=f"k:{rid}")


def approve(rid, n): return rpc("leadx_transition_discovery_request", p_request_id=rid, p_decision="approve", p_actor="t", p_approved_leads=n)
def consume(tid, rid): return rpc("consume_tenant_discovery_slot", p_tenant_id=tid, p_request_id=rid)
def settle(tid, rid, res, n=0): return rpc("leadx_settle_discovery_reservation", p_reservation_id=res, p_tenant_id=tid, p_settlement_key=f"k:{rid}", p_committed=n, p_released=0)


def delivered(tid, key, days_ago=0):
    lead = add("leads_global", name="Quota Dental", fingerprint=str(uuid.uuid4()))["id"]
    return add("lead_assignments", tenant_id=tid, lead_id=lead, vertical="dentist", assignment_idempotency_key=key, status="new",
               delivered_at=(datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat())["id"]


# 1. Two quotas, and parallel requests for the last leads.
t = tenant(10, 500)
assert (left(t), left(t, "list")) == (10, 500)
with ThreadPoolExecutor(16) as pool:
    got = list(pool.map(lambda _: rpc("reserve_tenant_lead_slot", p_tenant_id=t), range(40)))
assert got.count(True) == 10 and left(t) == 0 and left(t, "list") == 500, (got.count(True), quota(t))
print("parallel single leads stop at the limit: ok")

t = tenant(10, 0)
with ThreadPoolExecutor(8) as pool:
    made = list(pool.map(lambda _: request(t, 4), range(8)))
assert sum(m[2]["ok"] for m in made) == 2 and left(t) == 2, quota(t)
print("parallel requests stop at the limit: ok")

# 2. One request: counted once, the rest comes back, rejected and withdrawn requests cost nothing.
t = tenant(100, 0)
rid, res, _ = request(t, 20)
assert approve(rid, 15)["ok"] and left(t) == 80
assert all(consume(t, rid) for _ in range(6)) and left(t) == 80
rpc("release_tenant_discovery_slot", p_tenant_id=t, p_request_id=rid)   # one save failed
done = settle(t, rid, res, 3)                                            # the caller's number does not matter
assert (done["committed"], done["released"]) == (5, 15) and settle(t, rid, res)["replayed"]
assert quota(t)["verified"] | {"limit": 0} == {"limit": 0, "extra": 0, "used": 5, "reserved": 0, "left": 95}, quota(t)
assert consume(t, rid) is False                                          # a late worker after the end
rid, _, _ = request(t, 30)
assert left(t) == 65 and rpc("leadx_transition_discovery_request", p_request_id=rid, p_decision="reject", p_actor="t")["released"] == 30 and left(t) == 95
print("a request is counted once and gives the rest back: ok")

# 3. Agency and clients.
a = tenant(1000, 5000, plan="agency")
c1, c2 = (tenant(0, 0, plan="starter", parent_tenant_id=a) for _ in range(2))
give = lambda c, v, l=None: rpc("leadx_set_client_quota", p_parent=a, p_client=c, p_verified=v, p_list=l)
with ThreadPoolExecutor(2) as pool:                                      # both cannot get 600 of 1,000
    both = list(pool.map(lambda c: give(c, 600, 0)["ok"], (c1, c2)))
assert sorted(both) == [False, True], both
assert give(c1, 300, 4000)["ok"] and give(c2, 200, 0)["ok"]
assert (left(a), left(a, "list"), left(c1), left(c1, "list"), left(c2, "list")) == (500, 1000, 300, 4000, 0), quota(a)
for _ in range(50):
    assert rpc("reserve_tenant_lead_slot", p_tenant_id=c1)
assert give(c1, 0)["ok"] and left(a) == 750, quota(a)                    # what the client used stays charged to the agency
assert give(c1, 900)["reason"] == "quota_exceeds_available"
assert give(str(uuid.uuid4()), 1)["reason"] == "client_not_found"
assert give(c1, 300)["ok"]
http.patch(f"tenants?id=eq.{a}", json={"plan": "free", "leads_per_month_limit": 10, "list_leads_per_month_limit": 100})  # agency cancels
assert left(a) == 0 and left(c1) + left(c2) <= 10 and left(c1, "list") <= 100, (quota(c1), quota(c2))
http.patch(f"tenants?id=eq.{c2}", json={"plan": "growth", "leads_per_month_limit": 1500, "stripe_subscription_id": f"sub_{c2}"})
assert left(c2) == 1500                                                  # a client that pays itself is on its own
print("agency and clients share one quota: ok")

# 4. Bad leads.
t = tenant(100, 100)
usage = dict(tenant_id=t, period=datetime.now(timezone.utc).date().replace(day=1).isoformat(), leads_delivered=10, list_delivered=10)
add("usage_log", **usage)
credit = lambda aid, kind="dead_phone", client=True: rpc("leadx_credit_lead", p_tenant_id=t, p_assignment_id=aid, p_type=kind, p_detail={"source": "client_report"} if client else {}, p_by_client=client)
one = delivered(t, f"bulk:{uuid.uuid4()}")
assert credit(one)["kind"] == "list" and credit(one, "dead_email")["already_credited"] and credit(one, "manual", False)["already_credited"]
assert (left(t), left(t, "list")) == (90, 91)
with ThreadPoolExecutor(8) as pool:
    many = list(pool.map(lambda n: credit(delivered(t, f"v{n}:{uuid.uuid4()}")), range(8)))
assert sum(m.get("credited", 0) for m in many) == 5 and {m.get("error") for m in many} == {None, "monthly_cap"} and left(t) == 95, many
assert credit(delivered(t, f"old:{uuid.uuid4()}", 20))["error"] == "too_old"
assert credit(delivered(t, f"op:{uuid.uuid4()}"), "manual", False)["credited"] == 1   # an operator is not capped
t2 = tenant(5, 5)                                                        # nothing delivered this month yet: the credit is not lost
aid = delivered(t2, f"x:{uuid.uuid4()}")
assert rpc("leadx_credit_lead", p_tenant_id=t2, p_assignment_id=aid, p_type="bounce")["ok"] and left(t2) == 6
assert rpc("leadx_credit_lead", p_tenant_id=t, p_assignment_id=aid, p_type="bounce")["error"] == "assignment_not_found"  # another customer's lead
print("bad leads are credited once and capped: ok")

# 5. Exclusivity: "not set" means shared; only an exclusive target blocks others, for the same offer and place.
owner, other = tenant(10, 10), tenant(10, 10)
for setting, blocked in ((None, False), ("shared", False), ("exclusive", True)):
    icp = add("icp_profiles", tenant_id=owner, name=f"x{setting}", vertical="dentist", geo=["Austin, TX"], offer_category="seo", **({"exclusivity": setting} if setting else {}))
    if setting is None:
        http.patch(f"icp_profiles?id=eq.{icp['id']}", json={"exclusivity": None})
    lead = add("leads_global", name="Quota Dental", fingerprint=str(uuid.uuid4()))["id"]
    add("lead_assignments", tenant_id=owner, lead_id=lead, icp_id=icp["id"], vertical="dentist", offer_category="seo", status="new")
    taken = lambda who, geo="Austin, TX", offer="seo": rpc("check_exclusivity", p_lead_id=lead, p_tenant_id=who, p_vertical="dentist", p_geo=[geo], p_offer_category=offer)
    assert taken(other) is blocked, setting
    assert not taken(owner) and not taken(other, geo="Waco, TX") and not taken(other, offer="payroll"), setting
print("exclusivity: not set means shared: ok")


# 6. Proven leads: a third quota that behaves like the others, with one month of carry-over.
from app.core.plans import PLANS  # noqa: E402  (the server's own numbers; the database must agree)

for name, spec in PLANS.items():
    assert rpc("leadx_plan_proven", p_plan=name) == spec["proven_leads_per_month"], name


def reserve(tid, size, kind="proven"):
    rid, res = str(uuid.uuid4()), str(uuid.uuid4())
    add("discovery_requests", id=rid, tenant_id=tid, vertical="dentist", requested_leads=size, approved_leads=size, status="approved", reservation_id=res, settlement_key=f"k:{rid}")
    return rid, res, rpc("leadx_reserve_discovery_quota", p_reservation_id=res, p_tenant_id=tid, p_request_id=rid, p_requested=size, p_settlement_key=f"k:{rid}", p_kind=kind)


def usage(tid): return http.get(f"usage_log?tenant_id=eq.{tid}&order=period.desc").json()[0]


t = tenant(50, 50, proven_leads_per_month_limit=10)
with ThreadPoolExecutor(12) as pool:
    won = [r for r in pool.map(lambda _: reserve(t, 3), range(12)) if r[2]["ok"]]
assert len(won) == 3 and left(t, "proven") == 1 and left(t) == 50 and left(t, "list") == 50, (len(won), quota(t))
with ThreadPoolExecutor(12) as pool:
    assert sum(pool.map(lambda _: rpc("reserve_tenant_lead_slot", p_tenant_id=t, p_tier="A", p_kind="proven"), range(12))) == 1
rid, res, _ = won[0]
assert rpc("consume_tenant_discovery_slot", p_tenant_id=t, p_request_id=rid, p_tier="A") is True
for _ in range(2):  # settling twice changes nothing
    rpc("leadx_settle_discovery_reservation", p_reservation_id=res, p_tenant_id=t, p_settlement_key=f"done:{rid}", p_committed=1, p_released=2)
q = quota(t)
assert (q["proven"]["used"], q["proven"]["reserved"], q["proven"]["left"]) == (2, 6, 2) and q["verified"]["used"] == 0, q
rid, res, _ = reserve(t, 2, "verified")
assert rpc("consume_tenant_discovery_slot", p_tenant_id=t, p_request_id=rid, p_tier="A") and quota(t)["verified"]["used"] == 1 and quota(t)["proven"]["used"] == 2
lead = add("leads_global", name="Proven Dental", fingerprint=str(uuid.uuid4()))["id"]
a = add("lead_assignments", tenant_id=t, lead_id=lead, vertical="dentist", status="new", quota_kind="proven", delivered_at=datetime.now(timezone.utc).isoformat())["id"]
for _ in range(2):
    rpc("leadx_credit_lead", p_tenant_id=t, p_assignment_id=a, p_type="dead_phone")
assert left(t, "proven") == 3 and quota(t)["verified"]["used"] == 1, quota(t)
before = quota(t)
assert [rpc("leadx_add_lead_pack", p_tenant_id=t, p_payment_ref=f"pack:{t}", p_kind="proven", p_leads=100, p_amount=9900, p_currency="USD") for _ in range(2)] == [True, False]
after = quota(t)
assert after["proven"]["left"] == before["proven"]["left"] + 100 and after["verified"] == before["verified"] and after["list"] == before["list"]
print("proven: own quota, no overselling, settled and credited and topped up once: ok")

month = datetime.now(timezone.utc).date().replace(day=1)
last = (month - timedelta(days=1)).replace(day=1)
older = (last - timedelta(days=1)).replace(day=1)


def with_last_month(since, **row):
    tid = tenant(10, 10, plan="proven", proven_since=str(since))
    if row:
        add("usage_log", tenant_id=tid, period=str(last), **row)
    return tid


for what, since, row, expected in (
        ("unused part", older, {"proven_delivered": 150}, 400 + 250), ("nothing used, no row", older, {}, 800), ("never more than one month", older, {"proven_carried": 400}, 800),
        ("carried leads are used first", older, {"proven_carried": 400, "proven_delivered": 500}, 700), ("all used", older, {"proven_delivered": 400}, 400),
        ("month before the migration", month, {"leads_delivered": 5}, 400), ("pack stays, plan part used", older, {"proven_extra": 100, "proven_extra_used": 30, "proven_delivered": 430}, 470)):
    tid = with_last_month(since, **row)
    assert left(tid, "proven") == expected, (what, quota(tid))
    assert rpc("reserve_tenant_lead_slot", p_tenant_id=tid, p_tier="A", p_kind="proven") and left(tid, "proven") == expected - 1, (what, quota(tid))
poor = tenant(10, 10, plan="free", proven_since=str(older))
http.patch(f"tenants?id=eq.{poor}", json={"plan": "proven"})
assert left(poor, "proven") == 400 + 3, quota(poor)  # an upgrade does not make last month bigger
print("proven carry-over: ok")

agency = tenant(100, 100, plan="agency", proven_leads_per_month_limit=20)
kids = [tenant(0, 0, plan="starter", parent_tenant_id=agency) for _ in range(2)]
assert left(kids[0], "proven") == 0, quota(kids[0])
with ThreadPoolExecutor(2) as pool:
    given = list(pool.map(lambda k: rpc("leadx_set_client_quota", p_parent=agency, p_client=k, p_verified=0, p_list=0, p_proven=15), kids))
assert sorted(g["ok"] for g in given) == [False, True] and left(agency, "proven") == 5, (given, quota(agency))
print("proven: an agency cannot give the same leads twice: ok")

# 7. Leads from a client's own packs and credits are not charged to the agency; plan leads it used before the pack are.
agency = tenant(100, 100, plan="agency", proven_leads_per_month_limit=100)
kid, kid2 = (tenant(0, 0, plan="starter", parent_tenant_id=agency) for _ in range(2))
pack = lambda tid, kind, n: rpc("leadx_add_lead_pack", p_tenant_id=tid, p_payment_ref=f"pack:{uuid.uuid4()}", p_kind=kind, p_leads=n, p_amount=100, p_currency="USD")
for kind in ("verified", "list", "proven"):
    assert pack(kid, kind, 5)
    if kind == "list":
        http.patch(f"usage_log?tenant_id=eq.{kid}", json={"list_delivered": 5})
    else:
        assert all(rpc("reserve_tenant_lead_slot", p_tenant_id=kid, p_kind=kind) for _ in range(5))
    assert (left(kid, kind), left(agency, kind)) == (0, 100), (kind, quota(agency))
share = lambda n: rpc("leadx_set_client_quota", p_parent=agency, p_client=kid2, p_verified=n, p_list=0)["ok"]
assert share(50) and all(rpc("reserve_tenant_lead_slot", p_tenant_id=kid2) for _ in range(50)) and share(0) and left(agency) == 50
assert pack(kid2, "verified", 5) and (left(kid2), left(agency)) == (5, 50), quota(agency)
assert all(rpc("reserve_tenant_lead_slot", p_tenant_id=kid2) for _ in range(5)) and (left(kid2), left(agency)) == (0, 50), quota(agency)
print("a client's own packs are not charged to the agency: ok")

# 8. One booking, one entry.
with ThreadPoolExecutor(8) as pool:
    codes = list(pool.map(lambda _: http.post("lead_tasks", json={"tenant_id": agency, "title": "Call", "description": "cal:u1"}).status_code, range(8)))
assert sorted(codes) == [201] + [409] * 7, codes
for _ in range(2):  # other tasks may repeat, and another workspace has its own bookings
    add("lead_tasks", tenant_id=agency, title="Call", description="call back")
add("lead_tasks", tenant_id=kid, title="Call", description="cal:u1")
print("a booking is stored once: ok")

# 9. A bad batch is given back whole, once, and only when it is finished and big enough. A proven lead is held for its owner.
def batch(tid, n, kind="proven", key="req"):
    """A delivered request (key "req") or a direct run of n leads, with what it spent. Returns its assignments and its reservation."""
    rid, run = str(uuid.uuid4()), str(uuid.uuid4())
    if key == "req":
        rid, res, _ = reserve(tid, n, kind)
    ids = []
    for _ in range(n):
        lead = add("leads_global", name="Batch Dental", fingerprint=str(uuid.uuid4()))["id"]
        assert rpc("consume_tenant_discovery_slot", p_tenant_id=tid, p_request_id=rid) if key == "req" else rpc("reserve_tenant_lead_slot", p_tenant_id=tid, p_kind=kind)
        ids.append(add("lead_assignments", tenant_id=tid, lead_id=lead, vertical="dentist", status="new", quota_kind=kind, delivered_at=datetime.now(timezone.utc).isoformat(),
                       assignment_idempotency_key=f"{run}:{lead}", **({"discovery_request_id": rid} if key == "req" else {}))["id"])
    return (ids, lambda: settle(tid, rid, res)) if key == "req" else (ids, None)


def give_back(tid, aid, client=True, **more):
    """client: the customer's own claim. Otherwise our check, or a report that an admin confirmed (qa.resolve_bad_lead writes only its id)."""
    return rpc("leadx_credit_lead", p_tenant_id=tid, p_assignment_id=aid, p_type="closed_business" if client else "manual",
               p_detail={"source": "client_report", **more} if client else {"report_id": "r1"}, p_by_client=client)


for kind, key in (("proven", "req"), ("verified", "run")):
    t = tenant(50, 50, proven_leads_per_month_limit=50)
    ids, end = batch(t, 20, kind, key)
    if end:
        end()
    until = (datetime.now(timezone.utc) + timedelta(days=60)).isoformat()
    http.patch(f"lead_assignments?tenant_id=eq.{t}", json={"exclusive_until": until})
    held = lambda: sum(bool(r["exclusive_until"]) for r in http.get(f"lead_assignments?tenant_id=eq.{t}&select=exclusive_until").json())
    got = [give_back(t, ids[0], False)["batch_credited"]]
    assert held() == (19 if kind == "proven" else 20), (kind, held())
    got += [give_back(t, i, False)["batch_credited"] for i in ids[1:3]]
    assert held() == (0 if kind == "proven" else 20), (kind, held())                 # only the hold of a proven lead ends with its refund
    assert got == [0, 0, 17] and left(t, kind) == 50, (kind, got, quota(t))          # 2 of 20 is not more than 10%, 3 is
    with ThreadPoolExecutor(8) as pool:
        again = list(pool.map(lambda i: (rpc("leadx_credit_batch", p_tenant_id=t, p_assignment_id=i), give_back(t, i).get("already_credited")), ids))
    assert again == [(0, True)] * 20 and quota(t)[kind] == {"limit": 50, "extra": 0, "used": 0, "reserved": 0, "left": 50}, quota(t)
    other_kind = "verified" if kind == "proven" else "proven"
    assert left(t, other_kind) == 50, quota(t)
t = tenant(100, 50, proven_leads_per_month_limit=100)                    # a small batch, and one that is still delivering
ids, end = batch(t, 19)
end()
assert [give_back(t, i, False)["batch_credited"] for i in ids[:3]] == [0, 0, 0] and left(t, "proven") == 84
ids, end = batch(t, 20)
http.patch(f"lead_assignments?id=eq.{ids[19]}", json={"status": "rejected", "delivery_status": "failed"})  # never saved: its quota was given back
rpc("release_tenant_discovery_slot", p_tenant_id=t, p_request_id=http.get(f"lead_assignments?id=eq.{ids[0]}").json()[0]["discovery_request_id"])
end()
assert [give_back(t, i, False)["batch_credited"] for i in ids[:3]] == [0, 0, 0], "19 real leads"
ids, end = batch(t, 20)
assert [give_back(t, i, False)["batch_credited"] for i in ids[:4]] == [0] * 4
end()
assert rpc("leadx_credit_batch", p_tenant_id=t, p_assignment_id=ids[0]) == 16 and left(t, "proven") == 100 - 16 - 16, quota(t)
t = tenant(50, 50)                                                       # above the monthly cap: single reports stop, the batch does not
for i in batch(t, 5, "verified", "run")[0]:
    assert give_back(t, i)["credited"] == 1
ids, _ = batch(t, 20, "verified", "run")
assert give_back(t, ids[0])["error"] == "monthly_cap"
assert [give_back(t, i, False)["batch_credited"] for i in ids[:3]] == [0, 0, 17] and left(t) == 50, quota(t)
for more, whole in (({}, 0), ({"need_wrong": None}, 0), ({"need_wrong": True}, 17)):  # a claim counts against the batch only when we checked it
    t = tenant(50, 50)
    ids, _ = batch(t, 20, "verified", "run")
    got = [give_back(t, i, **more) for i in ids[:3]]
    assert [g["credited"] for g in got] == [1, 1, 1] and [g["batch_credited"] for g in got] == [0, 0, whole], (more, got)
    assert rpc("leadx_credit_batch", p_tenant_id=t, p_assignment_id=ids[0]) == 0 and left(t) == 33 + whole, (more, quota(t))
print("a bad batch is credited whole, once: ok")

lead = add("leads_global", name="Held Dental", fingerprint=str(uuid.uuid4()))["id"]
sold = datetime.now(timezone.utc) - timedelta(days=20)
add("lead_assignments", tenant_id=t, lead_id=lead, vertical="dentist", status="new", offer_category="websites", quota_kind="proven",
    delivered_at=sold.isoformat(), exclusive_until=(sold + timedelta(days=60)).isoformat())
why = lambda offer: rpc("leadx_lead_reuse_ok", p_lead_id=lead, p_tenant_id=t2, p_offer=offer)
assert (why("websites"), why("booking")) == ("held_exclusively", None)
http.patch(f"lead_assignments?lead_id=eq.{lead}", json={"exclusive_until": (sold + timedelta(days=19)).isoformat()})
assert why("websites") is None
print("a proven lead is held against sellers of the same thing: ok")

# 10. The three-levels migration on a database that already has customers.
root = Path(__file__).resolve().parents[2]
files = sorted((root / "supabase" / "migrations").glob("*.sql"))
at = next(i for i, f in enumerate(files) if f.name.endswith("_leadx_three_levels.sql"))
psql = [os.environ["PB"] + "/psql", "-h", "127.0.0.1", "-p", os.environ["PGPORT"], "-U", "postgres", "-q"]
subprocess.run([*psql, "-c", "drop database if exists leadx_upgrade", "-c", "create database leadx_upgrade template template0 encoding 'UTF8' lc_collate 'C' lc_ctype 'C'"], check=True, capture_output=True)
subprocess.run([*psql, "-d", "leadx_upgrade", "-f", str(root / "scripts/local_stack/supabase_shim.sql")], capture_output=True)
subprocess.run([*psql, "-v", "ON_ERROR_STOP=1", "-d", "leadx_upgrade", *(a for f in files[:at] for a in ("-f", str(f)))], check=True, capture_output=True)
connect = lambda: psycopg2.connect(host="127.0.0.1", port=os.environ["PGPORT"], user="postgres", dbname="leadx_upgrade")
site, ops = connect(), connect()


def sql(text, *values):
    with site.cursor() as cur:
        cur.execute(text, values)
        rows = cur.fetchall() if cur.description else []
    site.commit()
    return rows


def migrate():  # as scripts/apply_supabase_schema.py does it
    try:
        with ops.cursor() as cur:
            cur.execute(files[at].read_text())
        ops.commit()
    except psycopg2.Error:
        ops.rollback()
        raise


old, new = str(uuid.uuid4()), str(uuid.uuid4())
sql("INSERT INTO tenants (id, name, slug, plan) VALUES (%s, 'Old', 'old', 'agency')", old)
sql("INSERT INTO icp_profiles (tenant_id, name, vertical, geo) VALUES (%s, 'x', 'dentist', '[]')", old)
with site.cursor() as cur, ops.cursor() as limit:  # a slow read on the live site
    limit.execute("SET statement_timeout = '20s'")
    ops.commit()
    cur.execute("SELECT 1 FROM tenants")
    began = time.time()
    try:
        migrate()
        raise SystemExit("the migration ran through a lock")
    except psycopg2.errors.LockNotAvailable:
        assert time.time() - began < 10
site.commit()
migrate()
sql("INSERT INTO tenants (id, name, slug, plan) VALUES (%s, 'New', 'new', 'agency')", new)
assert sql("SELECT require_need FROM icp_profiles") == [(False,)]
sql("UPDATE icp_profiles SET require_need = true")
migrate()                                                                # again: nothing changes
assert sql("SELECT require_need FROM icp_profiles") == [(True,)]
sql("INSERT INTO icp_profiles (tenant_id, name, vertical, geo) VALUES (%s, 'y', 'dentist', '[]')", new)
assert sql("SELECT require_need FROM icp_profiles WHERE tenant_id = %s", new) == [(None,)]
names = "tenants_plan_check_15_4 tenants_pending_plan_check_15_5 crypto_payments_plan_check crypto_payments_pack_kind_check lead_pack_purchases_kind_check tenants_proven_leads_per_month_limit_check quota_reservations_kind_check lead_assignments_quota_kind_check bulk_orders_opened_within_days_check".split()
assert sql("SELECT count(*) FROM pg_constraint WHERE conname = ANY(%s) AND convalidated", names) == [(len(names),)]
carried = lambda tid: sql("SELECT carried FROM leadx_unused_proven(%s)", tid)[0][0]
for months, expected in ((0, (0, 0)), (1, (0, 1500)), (2, (1500, 1500))):  # months after the migration: (existing workspace, signed up in the month of the migration)
    assert (carried(old), carried(new)) == expected, (months, carried(old), carried(new))
    sql("UPDATE tenants SET proven_since = proven_since - interval '1 month'")
site.close(), ops.close()
print("migration of a live database: ok")
