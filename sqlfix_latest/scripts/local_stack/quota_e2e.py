"""The quota rules against a real Postgres. Run inside stack.sh.

Proves: two quotas do not touch each other, parallel requests never pass the limit, a request is counted once and gives back the rest,
an agency and its clients together never pass the agency's limit, and a bad lead is credited once and only up to the monthly cap, and "exclusivity not set" means shared.
"""
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx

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
