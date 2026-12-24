"""Automatic leads: who runs a round, what happens when it cannot, and what a used-up area suggests."""
from datetime import datetime, timezone

import pytest

from app.integrations.prod import bulk_orders, schedules
from app.integrations.prod.open_data import RELATED, nearest, taxonomy_terms


@pytest.fixture
def due(fake_supabase, monkeypatch):
    monkeypatch.setattr(schedules, "_sb", lambda: fake_supabase)
    row = {"id": "s1", "tenant_id": "t1", "kind": "list", "industry": "dentist", "params": {"country": "US", "region": "TX"}, "target_new_leads": 50,
           "interval_hours": 168, "active": True, "next_run_at": "2026-01-01T00:00:00+00:00", "created_by": "customer:u1"}
    fake_supabase.store[schedules.TABLE] = [row]
    return fake_supabase, row


def quota_left(monkeypatch, left):
    monkeypatch.setattr("app.integrations.prod.quota.quota", lambda sb, tid: {"list": {"left": left}, "verified": {"left": left}})


def test_a_round_orders_once_and_never_more_than_the_quota(due, monkeypatch):
    sb, row = due
    seen = []
    quota_left(monkeypatch, 30)
    monkeypatch.setattr(bulk_orders, "create", lambda tid, **kw: seen.append(kw) or {"id": "o1"})
    before = dict(row)
    assert schedules.fire(before) == "started"
    assert schedules.fire(before) is None  # a second worker holding the same old row
    assert len(seen) == 1 and seen[0]["requested"] == 30 and seen[0]["key"] == f"auto:s1:{before['next_run_at']}"
    assert sb.rows(schedules.TABLE)[0]["last_result"] == {"status": "started", "order_id": "o1"}


def test_no_quota_goes_on_when_the_month_starts(due, monkeypatch):
    sb, row = due
    quota_left(monkeypatch, 0)
    row["interval_hours"] = 24 * 90
    assert schedules.fire(dict(row)) == "quota"
    nxt = datetime.fromisoformat(sb.rows(schedules.TABLE)[0]["next_run_at"])
    assert nxt.day == 1 and nxt > datetime.now(timezone.utc)


def test_a_failure_is_tried_again_within_the_hour(due, monkeypatch):
    sb, row = due
    quota_left(monkeypatch, 10)
    monkeypatch.setattr(bulk_orders, "create", lambda tid, **kw: (_ for _ in ()).throw(ConnectionError()))
    assert schedules.fire(dict(row)) == "failed"
    wait = datetime.fromisoformat(sb.rows(schedules.TABLE)[0]["next_run_at"]) - datetime.now(timezone.utc)
    assert 0 < wait.total_seconds() <= 3600


def test_nearby_places_are_near_and_related_industries_are_known():
    rows = [("Austin", "TX", 800, -97.7, 30.3), ("Round Rock", "TX", 90, -97.7, 30.5), ("San Antonio", "TX", 700, -98.5, 29.4), ("El Paso", "TX", 300, -106.5, 31.8),
            ("Tinytown", "TX", 3, -97.6, 30.3), ("Austin", "MN", 20, -93.0, 43.7)]
    assert [r["city"] for r in nearest(rows, "TX", "austin")] == ["San Antonio", "Round Rock"]  # large and near first; El Paso is too far
    states = [("", "TX", 9000, -99.0, 31.0), ("", "OK", 2000, -97.0, 35.5), ("", "ME", 500, -69.0, 45.0)]
    assert [r["region"] for r in nearest(states, "TX", "")] == ["OK"]
    assert nearest(rows, "TX", "nowhere") == []
    assert all(taxonomy_terms(name) for names in RELATED.values() for name in names)
