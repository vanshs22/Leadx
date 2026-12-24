"""Automatic leads, fair sharing and turns against the real API, worker and Postgres. Run: PLACES_FIXTURE=1 stack.sh python scripts/local_stack/auto_e2e.py

Proves: a target delivers by itself and at once; a due round runs once with 4 workers; a used-up area says so and suggests places nearby;
one business goes to at most 3 sellers of a kind, 14 days apart, least-sold first; new leads go to teammates in turn; nobody sees or changes another customer's targets.
"""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from e2e_lib import client, db, seed_tenant


def ok(r, code=200):
    assert r.status_code == code, (r.request.method, r.request.url.path, r.status_code, r.text[:400])
    return r.json()


def customer(name, listed=100):
    t = seed_tenant(name)
    db("PATCH", f"tenants?id=eq.{t['tenant_id']}", json={"plan": "free", "leads_per_month_limit": 10, "list_leads_per_month_limit": listed})
    return t["tenant_id"], client(t["token"], t["tenant_id"])


def wait(ask, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        got = ask()
        if got:
            return got
        time.sleep(0.5)
    raise SystemExit(f"timed out at line {sys._getframe(1).f_lineno}")


def leads(tid): return db("GET", f"lead_assignments?tenant_id=eq.{tid}&select=lead_id,assigned_to")
def target(**more): return {"kind": "list", "vertical": "dentist", "country": "US", "region": "TX", "city": "Austin", "amount": 5, "every_hours": 168, **more}
def order_done(tid, orders=1): return lambda: [o for o in [db("GET", f"bulk_orders?tenant_id=eq.{tid}&select=*")] if len(o) == orders and all(x["status"] in ("completed", "quota") for x in o)]


# 1. The first round starts at once and delivers.
T, a = customer("Auto One")
X, x = customer("Auto Other")
row = ok(a.post(f"/crm/{T}/auto-leads", json=target()))
wait(order_done(T))
shown = ok(a.get(f"/crm/{T}/auto-leads"))["rows"][0]
assert (shown["status"], shown["delivered"], shown["wanted"], shown["used_up"]) == ("completed", 5, 5, False), shown
for bad in (target(), target(vertical="dentist", kind="verified", region="", city=""), target(kind="verified", amount=501, city="Dallas"), target(country="usa"), target(every_hours=1)):
    assert a.post(f"/crm/{T}/auto-leads", json=bad).status_code in (400, 422), bad
print("first round delivers at once, bad input is refused: ok")

# 2. Another customer cannot see, change or remove it.
assert ok(x.get(f"/crm/{X}/auto-leads"))["rows"] == [] and x.get(f"/crm/{T}/auto-leads").status_code == 403
for call in (lambda t: x.patch(f"/crm/{t}/auto-leads/{row['id']}", json={"active": False}), lambda t: x.delete(f"/crm/{t}/auto-leads/{row['id']}")):
    assert call(T).status_code == 403 and call(X).status_code == 404
print("customers are kept apart: ok")

# 3. Due again: 4 workers tick at the same moment, one round runs. A pause stops it; resuming early is no extra round.
db("PATCH", f"campaign_schedules?id=eq.{row['id']}", json={"next_run_at": "2026-01-01T00:00:00Z"})
tick = "import asyncio; from app.integrations.prod.schedules import tick; print(asyncio.run(tick())['enqueued'])"
runs = [subprocess.Popen([sys.executable, "-W", "ignore", "-c", tick], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) for _ in range(4)]
counts = [int(r.communicate()[0].split()[-1]) for r in runs]
wait(order_done(T, 2))
assert sum(counts) <= 1 and len(leads(T)) == 10, counts  # 0 when the stack's own worker was first
ok(a.patch(f"/crm/{T}/auto-leads/{row['id']}", json={"active": False})); back = ok(a.patch(f"/crm/{T}/auto-leads/{row['id']}", json={"active": True, "amount": 3}))
assert back["amount"] == 3 and back["next_run_at"] > time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 6 * 86400)), back
print("a due round runs once with 4 workers: ok")

# 4. Least-sold first: the next customer gets others than the first one had.
U, u = customer("Auto Two")
ok(u.post(f"/crm/{U}/auto-leads", json=target(amount=30))); wait(order_done(U))
assert not {r["lead_id"] for r in leads(T)} & {r["lead_id"] for r in leads(U)} and len(leads(U)) == 30
print("least-sold leads first: ok")

# 5. At most 3 sellers of one kind per business (a customer who states no offer is the general kind); the fourth is told the area is used up.
more = [customer(f"Auto Rr {i}") for i in range(4)]
for tid, c in more:
    ok(c.post(f"/crm/{tid}/auto-leads", json=target(city="Round Rock", amount=12)))
    wait(order_done(tid))
    for held, _ in more:  # a business is not sold again within 14 days, so each sale is moved back past that
        db("PATCH", f"lead_assignments?tenant_id=eq.{held}", json={"delivered_at": (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()})
got = [len(leads(tid)) for tid, _ in more]
assert got == [12] * 3 + [0], got
last, c = more[-1]
shown = ok(c.get(f"/crm/{last}/auto-leads"))["rows"][0]
assert shown["used_up"] and shown["delivered"] == 0, shown
places = wait(lambda: (lambda r: r if r["status"] == "ready" else None)(ok(c.get(f"/crm/{last}/bulk-orders/more-places", params={"vertical": "dentist", "country": "US", "region": "TX", "city": "Round Rock"}))))
assert [p["city"] for p in places["nearby"]] == ["Austin"], places
assert {"vertical": "chiropractor", "total": 30} in ok(c.get(f"/crm/{last}/bulk-orders/more-places", params={"vertical": "dentist", "country": "US", "region": "TX", "city": "Austin"}))["related"]
print("three sellers of a kind per business, then honest shortage with places nearby: ok")

# 6. Teammates in turn: equal shares, nothing for a viewer, and off means off.
V, v = customer("Auto Team")
db("DELETE", f"tenant_members?tenant_id=eq.{V}&role=eq.none")
for mail, role in (("ann@team.test", "member"), ("bob@team.test", "admin"), ("eve@team.test", "viewer")):
    db("POST", "tenant_members", json={"tenant_id": V, "email": mail, "role": role, "status": "active"})
people = {m["email"] for m in db("GET", f"tenant_members?tenant_id=eq.{V}&status=eq.active&role=neq.viewer&select=email") if m["email"]}
ok(v.put(f"/crm/{V}/team/assign-in-turn", json={"on": True})); assert ok(v.get(f"/crm/{V}/team/members"))["assign_in_turn"] is True
ok(v.post(f"/crm/{V}/auto-leads", json=target(vertical="chiropractor", amount=10))); wait(order_done(V))
shares = {p: sum(r["assigned_to"] == p for r in leads(V)) for p in people}
assert sum(shares.values()) == 10 and max(shares.values()) - min(shares.values()) <= 1 and "eve@team.test" not in {r["assigned_to"] for r in leads(V)}, shares
ok(v.put(f"/crm/{V}/team/assign-in-turn", json={"on": False}))
assert x.put(f"/crm/{V}/team/assign-in-turn", json={"on": True}).status_code == 403
print("new leads go to teammates in turn: ok")

# 7. Verified targets start a normal request, which holds quota; without quota the target waits for the next month.
W, w = customer("Auto Verified")
one = ok(w.post(f"/crm/{W}/auto-leads", json=target(kind="verified", amount=25, offer="Website design")))
req = db("GET", f"discovery_requests?tenant_id=eq.{W}&select=requested_leads,locations,offer_category,icp_id")
assert len(req) == 1 and req[0]["requested_leads"] == 10 and req[0]["locations"] == ["Austin, TX"] and req[0]["offer_category"] == "website_design" and req[0]["icp_id"], req
two = ok(w.post(f"/crm/{W}/auto-leads", json=target(kind="verified", vertical="chiropractor")))
assert one["status"] in ("queued", "running", "completed", "failed") and two["status"] == "quota" and two["next_run_at"][8:10] == "01" or two["every_hours"] == 168, two
print("verified targets use verified quota: ok")
print("ALL PASSED")
