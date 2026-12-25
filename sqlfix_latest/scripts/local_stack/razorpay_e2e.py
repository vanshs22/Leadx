"""Razorpay against the real API and Postgres, with a local stand-in for Razorpay itself.
Run: BILLING_PROVIDER=razorpay stack.sh python scripts/local_stack/razorpay_e2e.py

Proves: forged webhooks are refused; the plan follows Razorpay's real state, not the webhook's words; repeated and out-of-order webhooks
change nothing; an upgrade ends the old subscription; late payment keeps the plan for the grace days; a paid pack is added once and
stays into the next month; the sync job repairs a missed webhook.
"""
import hashlib
import hmac
import json
import os
import time
import uuid
from datetime import datetime, timezone

import httpx
from e2e_lib import API, client, db, seed_tenant

RZP = os.environ["RAZORPAY_API_BASE"]
DAY = 86400
A, B = seed_tenant("Razor Agency"), seed_tenant("Other Agency")
a, b = client(A["token"], A["tenant_id"]), client(B["token"], B["tenant_id"])
T = A["tenant_id"]


def ok(r, code=200):
    assert r.status_code == code, (r.request.url.path, r.status_code, r.text[:300])
    return r.json()


def at_razorpay(rid, **state): return ok(httpx.post(RZP + "/__set", json={"id": rid, **state}))


def hook(name, kind, rid, code=200, secret="rzp_whsec_local", **claims):
    body = json.dumps({"event": name, "payload": {kind: {"entity": {"id": rid, **claims}}}})
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return ok(httpx.post(API + "/billing/webhook/razorpay", content=body, headers={"x-razorpay-signature": sig}, timeout=30), code)


def tenant(tid=T): return db("GET", f"tenants?id=eq.{tid}&select=*")[0]
def checkout(plan): return ok(a.post("/billing/create-checkout-session", json={"plan": plan, "interval": "monthly"}))["session_id"]
def left(kind): return httpx.post(os.environ["SUPABASE_URL"] + "/rest/v1/rpc/leadx_quota", json={"p_tenant_id": T}, headers={"apikey": os.environ["SUPABASE_SERVICE_KEY"], "Authorization": "Bearer " + os.environ["SUPABASE_SERVICE_KEY"]}).json()[kind]["left"]


now = int(time.time())
db("PATCH", f"tenants?id=eq.{T}", json={"plan": "free", "leads_per_month_limit": 10, "list_leads_per_month_limit": 100})
assert a.post("/billing/create-checkout-session", json={"plan": "starter", "interval": "annual"}).status_code == 503
starter = checkout("starter")

# 1. Nobody gets a plan without paying.
hook("subscription.activated", "subscription", starter, code=400, secret="wrong")
assert httpx.post(API + "/billing/webhook/razorpay", content="{}").status_code == 400
hook("subscription.activated", "subscription", starter, status="active", plan_id="plan_agency_m")  # signed, but Razorpay itself says "created"
hook("subscription.activated", "subscription", "../payment_links/x", status="active")
assert tenant()["plan"] == "free"
print("forged and untrue webhooks change nothing: ok")

# 2. Paid: the plan comes from Razorpay's plan id.
at_razorpay(starter, status="active", current_start=now - DAY, current_end=now + 29 * DAY)
hook("subscription.activated", "subscription", starter)
hook("subscription.charged", "subscription", starter)
t = tenant()
assert (t["plan"], t["leads_per_month_limit"], t["list_leads_per_month_limit"], t["billing_status"]) == ("starter", 300, 5000, "active"), t
s = ok(a.get("/billing/status")); assert s["provider"] == "razorpay" and s["subscribed"] and s["plan"] == "starter", s
assert a.post("/billing/create-checkout-session", json={"plan": "starter", "interval": "monthly"}).status_code == 402
assert ok(a.get("/billing/invoices"))["invoices"][0]["amount"] == 12499
assert ok(b.get("/billing/invoices"))["invoices"] == [] and tenant(B["tenant_id"])["razorpay_subscription_id"] is None
print("payment gives the plan, only to the payer: ok")

# 3. Upgrade: the new subscription takes over, the old one is ended, and its late webhooks do nothing.
growth = checkout("growth")
at_razorpay(growth, status="active", current_start=now, current_end=now + 30 * DAY)
hook("subscription.activated", "subscription", growth)
assert httpx.get(f"{RZP}/v1/subscriptions/{starter}").json()["status"] == "cancelled"
hook("subscription.cancelled", "subscription", starter)
t = tenant(); assert (t["plan"], t["leads_per_month_limit"], t["razorpay_subscription_id"]) == ("growth", 1500, growth), t
assert "smaller plan" in a.post("/billing/create-checkout-session", json={"plan": "starter", "interval": "monthly"}).text
print("upgrade replaces the old subscription: ok")

# 3b. A tab from before the upgrade is paid: the bigger plan stays, the new subscription ends, an operator is told to refund.
old_tab = "sub_oldtab1"
at_razorpay(old_tab, status="active", plan_id="plan_starter_m", notes={"tenant_id": T}, current_start=now + 60, current_end=now + 30 * DAY)
assert hook("subscription.activated", "subscription", old_tab)["result"] == "refund_needed"
assert httpx.get(f"{RZP}/v1/subscriptions/{old_tab}").json()["status"] == "cancelled" and tenant()["razorpay_subscription_id"] == growth and tenant()["plan"] == "growth"
hook("subscription.cancelled", "subscription", old_tab)
assert len(db("GET", f"notifications?kind=eq.billing.refund_needed&tenant_id=eq.{T}")) == 1 and db("GET", f"billing_checkouts?payment_ref=eq.{old_tab}")[0]["state"] == "refund"
print("double payment keeps the bigger plan and asks for a refund: ok")

# 4. Late payment keeps the plan during the grace days, then recovers or ends.
at_razorpay(growth, status="pending"); hook("subscription.pending", "subscription", growth)
t = tenant(); assert t["plan"] == "growth" and t["billing_status"] == "past_due" and t["billing_grace_until"], t
at_razorpay(growth, status="active"); hook("subscription.pending", "subscription", growth, status="pending")  # old message, new truth
t = tenant(); assert t["billing_status"] == "active" and t["billing_grace_until"] is None, t
at_razorpay(growth, status="halted"); hook("subscription.halted", "subscription", growth)
t = tenant(); assert t["plan"] == "growth" and t["billing_status"] == "past_due" and t["billing_grace_until"], t  # Razorpay gave up early; the 3 days still count
assert a.post("/billing/create-checkout-session", json={"plan": "agency", "interval": "monthly"}).status_code == 402
db("PATCH", f"tenants?id=eq.{T}", json={"billing_grace_until": "2020-01-01T00:00:00Z"}); hook("subscription.halted", "subscription", growth)
assert tenant()["plan"] == "free"
at_razorpay(growth, status="active", current_start=now + 5, current_end=now + 31 * DAY); hook("subscription.charged", "subscription", growth)
assert tenant()["plan"] == "growth"
print("late payment, grace and recovery: ok")

# 5. Cancel at the end of the period; the webhook never arrives; the sync job ends the plan.
assert ok(a.post("/billing/cancel", json={}))["cancellation"] == "period_end"
s = ok(a.get("/billing/status")); assert s["plan"] == "growth" and s["cancellation_state"] == "period_end", s
at_razorpay(growth, status="cancelled")
db("PATCH", f"tenants?id=eq.{T}", json={"stripe_current_period_end": "2020-01-01T00:00:00Z"})
from app.integrations.prod import razorpay  # noqa: E402  (needs the stack's environment)
assert razorpay.sync_due() == {"checked": 1, "failed": 0}  # no open payment page is left
s = ok(a.get("/billing/status")); assert s["plan"] == "free" and not s["subscribed"] and s["cancellation_state"] == "active", s
lost = checkout("starter"); at_razorpay(lost, status="active", current_start=now + 90, current_end=now + 30 * DAY)
assert razorpay.sync_due() == {"checked": 1, "failed": 0} and tenant()["plan"] == "starter"  # paid, but the first webhook never came
ok(a.post("/billing/cancel", json={"immediate": True, "confirm": True})); assert tenant()["plan"] == "free"
print("cancel and missed webhook repair: ok")

# 6. Packs: added once, even when the month is already over its limit, and kept for the next month.
month = datetime.now(timezone.utc).strftime("%Y-%m-01")
db("DELETE", f"usage_log?tenant_id=eq.{T}")
db("POST", "usage_log", json={"tenant_id": T, "period": month, "leads_delivered": 700})  # used on the bigger plan before
assert left("verified") == 0
ok(a.post("/billing/lead-pack", json={"pack": "verified_100"}))
assert a.post("/billing/lead-pack", json={"pack": "free_stuff"}).status_code == 400
link = "plink_testpack1"
notes = {"tenant_id": T, "kind": "verified", "leads": "100"}
at_razorpay(link, status="created", notes=notes, amount=124900, currency="INR"); hook("payment_link.paid", "payment_link", link); assert left("verified") == 0
at_razorpay(link, status="paid")
assert hook("payment_link.paid", "payment_link", link)["result"] == "granted" and hook("payment_link.paid", "payment_link", link)["result"] == "duplicate"
assert left("verified") == 100, left("verified")
db("PATCH", f"usage_log?tenant_id=eq.{T}", json={"leads_delivered": 730})
last_month = "2020-01-01"
db("PATCH", f"usage_log?tenant_id=eq.{T}&period=eq.{month}", json={"period": last_month})
assert left("verified") == 10 + 70, left("verified")  # before the first lead of the new month
db("POST", "usage_log", json={"tenant_id": T, "period": month}); assert left("verified") == 10 + 70, left("verified")
assert any("100 verified" in (i["number"] or "") for i in ok(a.get("/billing/invoices"))["invoices"])
db("DELETE", f"usage_log?tenant_id=eq.{T}")
page = ok(a.post("/billing/lead-pack", json={"pack": "list_5000"}))["redirect_url"].split("/")[-1]; at_razorpay(page, status="paid")
assert razorpay.sync_due()["failed"] == 0 and left("list") == 5100, left("list")  # webhook lost
# An agency cannot turn used extra leads into unused ones by moving quota to and from a client.
db("PATCH", f"tenants?id=eq.{T}", json={"plan": "growth", "leads_per_month_limit": 1500}); child = str(uuid.uuid4())
db("POST", "tenants", json={"id": child, "name": "Client", "slug": child, "parent_tenant_id": T, "leads_per_month_limit": 1400})
db("PATCH", f"usage_log?tenant_id=eq.{T}", json={"rollover_credits": 100}); assert left("verified") == 200
db("PATCH", f"usage_log?tenant_id=eq.{T}", json={"leads_delivered": 200}); assert left("verified") == 0
db("PATCH", f"tenants?id=eq.{child}", json={"leads_per_month_limit": 0}); db("PATCH", f"usage_log?tenant_id=eq.{T}", json={"tier_a_count": 1})
db("PATCH", f"usage_log?tenant_id=eq.{T}", json={"period": last_month}); assert left("verified") == 1500, left("verified")
print("lead packs: added once, carried into the next month: ok")
