"""Three price levels. The quota functions themselves run against Postgres in scripts/local_stack/quota_e2e.py."""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.prod import billing_api
from app.core.plans import PLANS, proven_limit, wants_proof
from app.integrations.prod import discovery_requests, quality, quota
from app.integrations.prod.plan_change import plan_change

SQL = next((Path(__file__).parents[1] / "supabase" / "migrations").glob("*_leadx_three_levels.sql")).read_text()
LEFT = {"verified": {"left": 7}, "list": {"left": 8}, "proven": {"left": 9}}


def test_the_database_and_the_catalog_give_the_same_number_of_proven_leads():
    body = SQL.split("FUNCTION public.leadx_plan_proven", 1)[1].split("$$;", 1)[0]
    assert {k: int(n) for k, n in re.findall(r"WHEN '(\w+)' THEN (\d+)", body)} == {k: v["proven_leads_per_month"] for k, v in PLANS.items()}


def test_the_migration_checks_existing_rows_without_blocking_the_site():
    short, checks = re.split(r"(?m)^COMMIT;$", re.sub(r"--.*", "", SQL))
    assert re.search(r"SET lock_timeout = '5s';\s*BEGIN;", short)
    assert not re.search(r"ADD COLUMN[^,;]*\bCHECK\b", short)
    added = re.findall(r"ALTER TABLE public\.(\w+)\s+ADD CONSTRAINT (\w+)([^;]*);", SQL)
    assert len(added) == 9 and all(rule.endswith(" NOT VALID") for _, _, rule in added)
    assert re.findall(r"ALTER TABLE public\.(\w+) VALIDATE CONSTRAINT (\w+);", checks) == [(table, name) for table, name, _ in added] and "VALIDATE" not in short


def test_proof_is_the_default_only_for_the_plans_that_sell_it():
    assert {p for p in PLANS if wants_proof(p, None)} == {"proven", "agency", "managed"}
    assert wants_proof("free", True) and not wants_proof("proven", False)


@pytest.mark.parametrize("needs,kind", [(("a",), "proven"), ((), "verified")])
def test_a_request_reserves_and_checks_the_quota_of_its_audience(monkeypatch, needs, kind):
    monkeypatch.setattr("app.integrations.prod.offers.required_needs", lambda icp, offer=None: needs)
    monkeypatch.setattr(quota, "quota", lambda sb, tid: LEFT)
    seen = {}

    class Table:
        def __getattr__(self, _): return lambda *a, **k: self
        data = [{"id": "r"}]
    monkeypatch.setattr(discovery_requests, "get_supabase", lambda: type("DB", (), {"table": lambda s, n: Table()})())
    monkeypatch.setattr(discovery_requests, "reserve_request_quota", lambda sb, **k: seen.update(k) or {"ok": True})
    discovery_requests.create_request(tenant_id="t", vertical="dentist", locations=[], keywords=[], requested_leads=2, offer_category="seo", icp_id="i")
    assert seen["kind"] == kind
    assert quality._assignment_kind(None, "t", None, bool(needs)) == kind


def test_a_database_without_the_third_quota_keeps_using_verified(monkeypatch):
    monkeypatch.setattr("app.integrations.prod.offers.required_needs", lambda icp, offer=None: ("a",))
    monkeypatch.setattr(quota, "quota", lambda sb, tid: {k: LEFT[k] for k in ("verified", "list")})
    assert quota.request_kind(None, "t", "i", "seo") == "verified"


def test_a_plan_change_sets_the_proven_limit():
    now = datetime.now(timezone.utc)
    current = {"plan": "growth", "leads_per_month_limit": 1000, "list_leads_per_month_limit": 5000, "proven_leads_per_month_limit": None}
    assert plan_change(current, "proven", "active", new_cycle=True)["proven_leads_per_month_limit"] is None
    half = plan_change(current, "proven", "active", new_cycle=False, period_start=(now - timedelta(days=15)).isoformat(), period_end=(now + timedelta(days=15)).isoformat())
    assert 10 < half["proven_leads_per_month_limit"] < proven_limit("proven")


def test_managed_is_not_sold_online_and_a_missing_price_is_not_a_charge(monkeypatch):
    body = billing_api.CheckoutRequest(plan="managed", interval="monthly")
    with pytest.raises(HTTPException) as refused:
        billing_api.create_checkout_session(body, None, None)
    assert refused.value.status_code == 402
    monkeypatch.delenv("STRIPE_PRICE_PROVEN_MONTHLY", raising=False)
    with pytest.raises(HTTPException) as missing:
        billing_api._price_id("proven", "monthly")
    assert (missing.value.status_code, missing.value.detail) == (503, "This plan is not available yet.")
