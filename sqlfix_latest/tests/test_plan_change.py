"""One rule for both payment providers: what a subscription state does to a workspace's plan."""
import hashlib
import hmac
from datetime import datetime, timedelta, timezone

import pytest

from app.api.prod import billing_api
from app.integrations.prod import razorpay
from app.integrations.prod.plan_change import plan_change

NOW = datetime.now(timezone.utc)
GROWTH = {"plan": "growth", "leads_per_month_limit": 1500, "list_leads_per_month_limit": 25000}


def test_new_period_gives_the_full_plan_and_mid_period_upgrade_gives_the_rest_of_the_month():
    full = plan_change(GROWTH, "agency", "active", new_cycle=True)
    assert (full["plan"], full["leads_per_month_limit"], full["list_leads_per_month_limit"]) == ("agency", 4000, 50000)
    half = plan_change(GROWTH, "agency", "active", new_cycle=False, period_start=(NOW - timedelta(days=15)).isoformat(), period_end=(NOW + timedelta(days=15)).isoformat())
    assert half["plan"] == "agency" and 2700 <= half["leads_per_month_limit"] <= 2800


def test_a_repeated_event_keeps_the_limits_of_a_prorated_upgrade():
    upgraded = {"plan": "agency", "leads_per_month_limit": 2750, "list_leads_per_month_limit": 37500, "proven_leads_per_month_limit": 700}
    again = plan_change(upgraded, "agency", "active", new_cycle=False)
    assert again["plan"] == "agency" and not [k for k in again if k in upgraded and k != "plan"], again
    renewed = plan_change(upgraded, "agency", "active", new_cycle=True)
    assert (renewed["leads_per_month_limit"], renewed["list_leads_per_month_limit"]) == (4000, 50000)


def test_smaller_plan_waits_for_the_next_period():
    waiting = plan_change(GROWTH, "starter", "active", new_cycle=False)
    assert "plan" not in waiting and waiting["pending_plan"] == "starter" and waiting["pending_list_leads_per_month_limit"] == 5000
    assert plan_change({**GROWTH, "pending_plan": "starter"}, "growth", "active", new_cycle=True)["plan"] == "starter"


def test_late_payment_has_three_days_then_the_plan_ends():
    first = plan_change(GROWTH, "growth", "past_due", new_cycle=False)
    assert set(first) == {"billing_grace_until"}
    assert plan_change({**GROWTH, "billing_grace_until": (NOW + timedelta(hours=1)).isoformat()}, "growth", "past_due", new_cycle=False) == {}
    assert plan_change({**GROWTH, "billing_grace_until": (NOW - timedelta(hours=1)).isoformat()}, "growth", "past_due", new_cycle=False)["plan"] == "free"


@pytest.mark.parametrize("status,plan", [("canceled", "free"), ("unpaid", "free"), ("paused", None), ("incomplete", None)])
def test_ended_states(status, plan):
    assert plan_change(GROWTH, "growth", status, new_cycle=True).get("plan") == plan


def test_provider_choice(monkeypatch):
    for key in ("BILLING_PROVIDER", "STRIPE_SECRET_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET"):
        monkeypatch.delenv(key, raising=False)
    assert billing_api._provider() == "stripe"
    monkeypatch.setenv("RAZORPAY_KEY_ID", "k")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "s")
    assert billing_api._provider() == "razorpay"
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk")
    assert billing_api._provider() == "stripe"
    paying = {"plan": "growth", "billing_status": "active", "razorpay_subscription_id": "sub_1"}
    assert billing_api._live_provider(paying) == "razorpay"
    assert billing_api._live_provider({**paying, "plan": "free"}) is None


def test_webhook_signature_and_ids(monkeypatch):
    monkeypatch.delenv("RAZORPAY_WEBHOOK_SECRET", raising=False)
    assert not razorpay.signature_ok(b"{}", hmac.new(b"", b"{}", hashlib.sha256).hexdigest())  # no secret set: nothing is valid
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "w")
    good = hmac.new(b"w", b"{}", hashlib.sha256).hexdigest()
    assert razorpay.signature_ok(b"{}", good) and not razorpay.signature_ok(b"{ }", good) and not razorpay.signature_ok(b"{}", "é")
    monkeypatch.setattr(razorpay, "sync_subscription", lambda sid: sid)
    event = lambda rid: {"event": "subscription.charged", "payload": {"subscription": {"entity": {"id": rid}}}}
    assert razorpay.handle_event(event("sub_abc")) == "sub_abc"
    assert razorpay.handle_event(event("sub_abc/../../payments")) == "ignored" and razorpay.handle_event({}) == "ignored"
