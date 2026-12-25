"""Crypto payments and one-time Stripe packs against the real API and Postgres, with local stand-ins for the providers.
Run: WITH_WORKER=0 PYTHONPATH=$PWD stack.sh python scripts/local_stack/crypto_e2e.py"""
import hashlib
import hmac
import itertools
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
from e2e_lib import API, client, db, seed_tenant

NP, STRIPE = os.environ["NOWPAYMENTS_API_BASE"], os.environ["STRIPE_API_BASE"]
A, B, P = seed_tenant("Crypto Co"), seed_tenant("Card Co"), seed_tenant("Parent Agency")
a, b = client(A["token"], A["tenant_id"]), client(B["token"], B["tenant_id"])
T, U = A["tenant_id"], B["tenant_id"]
ids = itertools.count(int(time.time()) * 1000)


def ok(r, code=200):
    assert r.status_code == code, (r.request.url.path, r.status_code, r.text[:300])
    return r.json()


def tenant(tid=T): return db("GET", f"tenants?id=eq.{tid}&select=*")[0]
def days(tid=T): return round((datetime.fromisoformat(tenant(tid)["crypto_paid_until"]) - datetime.now(timezone.utc)).total_seconds() / 86400)
def quota(kind, tid=T):
    key = os.environ["SUPABASE_SERVICE_KEY"]
    return httpx.post(os.environ["SUPABASE_URL"] + "/rest/v1/rpc/leadx_quota", json={"p_tenant_id": tid}, headers={"apikey": key, "Authorization": "Bearer " + key}).json()[kind]["left"]


def notices(kind, tid=T): return len(db("GET", f"notifications?kind=eq.{kind}&tenant_id=eq.{tid}&select=id"))
def plan(c, name, interval="monthly", method="crypto", code=200): return ok(c.post("/billing/create-checkout-session", json={"plan": name, "interval": interval, "method": method}), code)
def invoice(page): return page["redirect_url"].split("iid=")[1]


def payment(inv, status="finished", **more):
    pid = next(ids); price = float(ok(httpx.get(f"{NP}/__invoice/{inv}"))["price_amount"])
    ok(httpx.post(NP + "/__set", json={"payment_id": pid, "invoice_id": int(inv), "payment_status": status, "price_amount": price, "price_currency": "usd", **more}))
    return pid


def ipn(pid, code=200, secret="np_ipn_local", **claims):
    message = {"payment_id": pid, "payment_status": "finished", "fee": {"serviceFee": 0, "currency": "usdttrc20"}, "actually_paid": 1.5, **claims}
    sig = hmac.new(secret.encode(), json.dumps(message, separators=(",", ":"), sort_keys=True).encode(), hashlib.sha512).hexdigest()
    return ok(httpx.post(API + "/billing/webhook/crypto", content=json.dumps(message), headers={"x-nowpayments-sig": sig}, timeout=30), code).get("result")


for tid in (T, U):
    db("PATCH", f"tenants?id=eq.{tid}", json={"plan": "free", "leads_per_month_limit": 10, "list_leads_per_month_limit": 100})
s = ok(a.get("/billing/status")); assert s["methods"] == ["razorpay", "stripe", "crypto"] and set(s["lead_packs"][0]["prices"]) == set(s["methods"]), s
assert a.post("/billing/create-checkout-session", json={"plan": "growth", "method": "cash"}).status_code in (400, 422)

# 1. Nothing is given without a real, full payment of the right price.
inv = invoice(plan(a, "growth"))
sent = ok(httpx.get(f"{NP}/__invoice/{inv}")); assert sent["price_amount"] == "149" and sent["ipn_callback_url"].endswith("/billing/webhook/crypto"), sent
pid = payment(inv, "waiting")
ipn(pid, code=400, secret="wrong")
assert httpx.post(API + "/billing/webhook/crypto", content="{}").status_code == 400
assert ipn(pid) == "waiting"  # signed and says finished, but NOWPayments itself says waiting
low = payment(inv, "partially_paid"); assert ipn(low) == "underpaid" and ipn(low) == "underpaid" and notices("billing.crypto_underpaid") == 1
assert ipn(payment(inv, price_amount=1)) == "mismatch" and ipn(payment(inv, price_currency="eur")) == "mismatch"
assert ipn(payment(inv, parent_payment_id=pid)) == "review" and ipn(payment(inv, invoice_id=1)) == "ignored"
assert tenant()["plan"] == "free" and tenant()["crypto_paid_until"] is None
print("forged, untrue, small and wrong payments change nothing: ok")

# 2. Paid: applied once, also when messages arrive together.
httpx.post(NP + "/__set", json={"payment_id": pid, "payment_status": "finished"})
with ThreadPoolExecutor(6) as pool: results = sorted(pool.map(lambda _: ipn(pid), range(6)))
assert results == ["applied"] + ["duplicate"] * 5, results
t = tenant(); assert (t["plan"], t["leads_per_month_limit"], t["list_leads_per_month_limit"], t["billing_status"]) == ("growth", 1500, 25000, "active") and 27 <= days() <= 31, t
s = ok(a.get("/billing/status")); assert s["provider"] == "crypto" and s["subscribed"] and s["cancellation_state"] == "period_end", s
assert ipn(payment(inv)) == "refund" and notices("billing.refund_needed") == 1 and 27 <= days() <= 31  # the same page paid twice
assert a.post("/billing/cancel", json={}).status_code == 409 and "Growth plan" in str(ok(a.get("/billing/invoices")))
print("a paid month is applied once: ok")

# 3. Renewal adds time; a bigger plan starts now; a smaller one and a card are refused while time is left.
plan(a, "starter", code=402); plan(a, "growth", method="stripe", code=402); plan(a, "agency", method="razorpay", code=402)
assert ipn(payment(invoice(plan(a, "growth")))) == "applied" and 57 <= days() <= 62
year = invoice(plan(a, "agency", "annual")); assert ok(httpx.get(f"{NP}/__invoice/{year}"))["price_amount"] == str(319 * 12)
old = invoice(plan(a, "growth"))  # opened before the upgrade, paid after it
assert ipn(payment(year)) == "applied" and tenant()["plan"] == "agency" and 364 <= days() <= 366
assert ipn(payment(old)) == "refund" and tenant()["plan"] == "agency"
print("renewal, upgrade and refused changes: ok")

# 4. Expiry. A lost message is repaired from the saved payment id.
from app.integrations.prod import nowpayments, subscription_reminders  # noqa: E402  (needs the stack's environment)
db("PATCH", f"tenants?id=eq.{T}", json={"stripe_current_period_end": (datetime.now(timezone.utc) + timedelta(days=4)).isoformat()})
import asyncio  # noqa: E402
asyncio.run(subscription_reminders.run_reminders()); assert notices("subscription_reminder") == 1
assert nowpayments.sync_due()["crypto_expired"] == 0 and tenant()["plan"] == "agency"
db("PATCH", f"tenants?id=eq.{T}", json={"crypto_paid_until": "2020-01-01T00:00:00Z"})
assert nowpayments.sync_due()["crypto_expired"] == 1
t = tenant(); assert (t["plan"], t["leads_per_month_limit"], t["billing_status"], t["crypto_paid_until"]) == ("free", 10, "canceled", None), t
assert ok(a.get("/billing/status"))["plan"] == "free"
lost = payment(invoice(plan(a, "starter")), "confirming"); assert ipn(lost) == "waiting"
httpx.post(NP + "/__set", json={"payment_id": lost, "payment_status": "finished"})
assert nowpayments.sync_due()["crypto_failed"] == 0 and tenant()["plan"] == "starter"
print("reminder, expiry and lost message: ok")


# 5. Stripe packs: only when the money arrived, once, and the card plan is not touched.
def stripe_event(name, obj, code=200):
    body = json.dumps({"id": f"evt_{next(ids)}", "object": "event", "type": name, "created": int(time.time()), "data": {"object": obj}}); ts = int(time.time())
    sig = hmac.new(os.environ["STRIPE_WEBHOOK_SECRET"].encode(), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()
    return ok(httpx.post(API + "/billing/webhook", content=body, headers={"stripe-signature": f"t={ts},v1={sig}"}, timeout=30), code)


db("PATCH", f"tenants?id=eq.{U}", json={"billing_status": "canceled"})  # new workspaces start as "active", which would hide a change
before = quota("verified", U)
ok(b.post("/billing/lead-pack", json={"pack": "verified_100", "method": "stripe"}))
form = ok(httpx.get(STRIPE + "/__log"))[-1]["form"]; assert form["mode"] == "payment" and form["line_items[0][price_data][unit_amount]"] == "1500", form
session = {"id": "cs_test_pack1", "object": "checkout.session", "mode": "payment", "payment_status": "unpaid", "amount_total": 1500, "currency": "usd",
           "metadata": {k: form[f"metadata[{k}]"] for k in ("tenant_id", "pack", "kind", "leads")}}
stripe_event("checkout.session.completed", session); assert quota("verified", U) == before
for _ in range(2): stripe_event("checkout.session.async_payment_succeeded", {**session, "payment_status": "paid"})
stripe_event("checkout.session.completed", {**session, "payment_status": "paid"})
assert quota("verified", U) == before + 100 and tenant(U)["billing_status"] != "active"
listed = quota("list", U); page = ok(b.post("/billing/lead-pack", json={"pack": "list_5000", "method": "crypto"})); pid = payment(invoice(page))
assert ipn(pid) == "applied" and ipn(pid) == "duplicate" and quota("list", U) == listed + 5000
print("lead packs by Stripe and crypto: ok")

# 6. A live card subscription blocks other ways to pay, also for a page that was opened before.
early = invoice(plan(b, "growth"))
db("PATCH", f"tenants?id=eq.{U}", json={"plan": "starter", "billing_status": "active", "stripe_subscription_id": "sub_card", "stripe_customer_id": "cus_card"})
plan(b, "growth", code=402); plan(b, "growth", method="razorpay", code=402); assert plan(b, "growth", method="stripe")["redirect_url"].startswith("https://billing.stripe.test")
assert ipn(payment(early)) == "refund" and tenant(U)["plan"] == "starter" and notices("billing.refund_needed", U) == 1
# An unpaid card subscription may be replaced; when Stripe ends it later, the crypto plan stays.
db("PATCH", f"tenants?id=eq.{U}", json={"plan": "free", "billing_status": "unpaid"})
assert ipn(payment(invoice(plan(b, "growth")))) == "applied"
stripe_event("customer.subscription.deleted", {"id": "sub_card", "customer": "cus_card", "status": "canceled", "metadata": {"tenant_id": U}})
stripe_event("invoice.payment_failed", {"id": "in_1", "customer": "cus_card", "metadata": {"tenant_id": U}})
assert (tenant(U)["plan"], tenant(U)["billing_status"]) == ("growth", "active")


# A card page from before the crypto payment is paid after it: the crypto time stays, the new subscription ends, an operator is told once.
def card(name, sid, plan_name):
    return stripe_event("customer.subscription." + name, {"id": sid, "customer": "cus_card", "status": "active", "metadata": {"tenant_id": U}, "current_period_start": int(time.time()) + 60, "current_period_end": int(time.time()) + 2592000,
                        "items": {"data": [{"id": "si_1", "price": {"id": f"price_{plan_name}_m", "recurring": {"interval": "month"}}}]}})


def unchanged(): return {k: v for k, v in tenant(U).items() if k not in ("updated_at", "stripe_event_created", "stripe_refund_at", "stripe_refund_amount_cents")}


kept = unchanged()
for sid, name in (("sub_small", "starter"), ("sub_big", "agency")):
    stripe_event("checkout.session.completed", {"id": "cs_" + sid, "object": "checkout.session", "mode": "subscription", "payment_status": "unpaid", "customer": "cus_other", "subscription": sid, "metadata": {"tenant_id": U, "interval": "annual"}})
    assert [card(e, sid, name).get("result") for e in ("created", "updated")] == ["refund_needed"] * 2
    assert httpx.get(f"{STRIPE}/v1/subscriptions/{sid}").json()["status"] == "canceled"
stripe_event("charge.refunded", {"id": "ch_1", "customer": "cus_card", "amount_refunded": 4900})  # the refund that the notice asks for
assert unchanged() == kept and notices("billing.refund_needed", U) == 3, (kept, unchanged())
RZP, rzp_sub = os.environ["RAZORPAY_API_BASE"], f"sub_late{next(ids)}"
ok(httpx.post(RZP + "/__set", json={"id": rzp_sub, "status": "active", "plan_id": "plan_starter_m", "notes": {"tenant_id": U}, "current_start": int(time.time()), "current_end": int(time.time()) + 2592000}))
from app.integrations.prod import razorpay  # noqa: E402
assert razorpay.sync_subscription(rzp_sub) == "refund_needed" and razorpay.sync_subscription(rzp_sub) == "ignored"
assert httpx.get(f"{RZP}/v1/subscriptions/{rzp_sub}").json()["status"] == "cancelled" and unchanged() == kept and notices("billing.refund_needed", U) == 4
# In the last days a card may take over, but never the subscription that was already refused.
db("PATCH", f"tenants?id=eq.{U}", json={"crypto_paid_until": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()})
suspended = tenant(U).get("billing_outbound_suspended")
stripe_event("charge.dispute.created", {"id": "dp_1", "customer": "cus_card", "status": "needs_response"})
assert tenant(U).get("billing_outbound_suspended") == suspended, "a card dispute must not stop a paid crypto plan"
plan(b, "starter", method="razorpay")  # renewing by card in the last days
assert card("updated", "sub_small", "starter")["result"] == "refund_needed" and tenant(U)["plan"] == "growth" and notices("billing.refund_needed", U) == 4
card("created", "sub_new", "growth")
assert tenant(U)["crypto_paid_until"] is None and (tenant(U)["plan"], tenant(U)["stripe_subscription_id"]) == ("growth", "sub_new")
print("one paid plan at a time: ok")

# 7. A client of an agency that pays with crypto leaves the agency's pool, and returns to it when the time ends.
db("PATCH", f"tenants?id=eq.{P['tenant_id']}", json={"plan": "agency", "leads_per_month_limit": 6000})
db("PATCH", f"tenants?id=eq.{T}", json={"plan": "free", "leads_per_month_limit": 100, "crypto_paid_until": None, "parent_tenant_id": P["tenant_id"]})
assert quota("verified", P["tenant_id"]) == 5900
assert ipn(payment(invoice(plan(a, "growth")))) == "applied" and quota("verified") == 1500 and quota("verified", P["tenant_id"]) == 6000
db("PATCH", f"tenants?id=eq.{T}", json={"crypto_paid_until": "2020-01-01T00:00:00Z"}); nowpayments.sync_due()
assert quota("verified", P["tenant_id"]) == 5990
print("agency client pays with crypto: ok")
