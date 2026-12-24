"""Free public counter, opening in steps, and who is at risk."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.api.prod import leads_api, workspace_api


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


@pytest.mark.parametrize("customer, risk", [
    ({"created_at": ago(3), "first_lead_at": None}, "No leads since signup"),
    ({"created_at": ago(0.1), "first_lead_at": None}, ""),
    ({"created_at": ago(30), "first_lead_at": ago(29), "billing_status": "past_due"}, "Payment failed"),
    ({"created_at": ago(30), "first_lead_at": ago(29), "week_delivered": 10, "week_bad": 3}, "Many bad leads"),
    ({"created_at": ago(30), "first_lead_at": ago(29), "week_delivered": 100, "week_bad": 3}, ""),
    ({"created_at": ago(30), "first_lead_at": ago(29), "week_delivered": 5, "week_failed_jobs": 5}, "Jobs fail"),
    ({"created_at": ago(30), "first_lead_at": ago(29), "paying": True, "week_delivered": 0}, "No leads this week"),
    ({"created_at": ago(30), "first_lead_at": ago(29), "paying": False, "week_delivered": 0}, ""),
    ({"name": "database file not applied yet"}, ""),
])
def test_risk(customer, risk):
    assert leads_api._risk(customer) == risk


def test_launch_numbers():
    rows = [{"created_at": ago(2), "first_lead_at": ago(1.5), "paying": True, "risk": ""}, {"created_at": ago(20), "first_lead_at": None, "risk": "No leads since signup"}, {}]
    assert leads_api._launch(rows) == {"workspaces": 2, "signups_7_days": 1, "got_first_lead": 1, "minutes_to_first_lead": 720.0, "paying": 1, "at_risk": 1}


def test_signups_stop_when_all_places_are_taken(monkeypatch):
    class Table:
        count, data = 5, []

        def __init__(self, name):
            self.name = name

        def __getattr__(self, _):
            return lambda *a, **k: self

        def insert(self, _):
            raise AssertionError("no workspace may be created")

    class Sb:
        table = staticmethod(Table)
    monkeypatch.setattr(workspace_api, "get_supabase", Sb)
    monkeypatch.setattr(workspace_api, "_confirmed", lambda *_: True)
    monkeypatch.setenv("LEADX_MAX_WORKSPACES", "5")
    with pytest.raises(HTTPException) as full:
        workspace_api._create("u", "a@example.test", None)
    assert full.value.status_code == 409 and "places are taken" in full.value.detail
    monkeypatch.setenv("LEADX_MAX_WORKSPACES", "6")
    with pytest.raises(AssertionError):
        workspace_api._create("u", "a@example.test", None)


def test_public_count_gives_numbers_only_and_limits_visitors(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.prod import bulk_orders_api, public_count_api
    from app.integrations.prod import open_data

    async def release():
        return "test"

    async def counted(*_):
        return {"total": 7, "phone": 6, "email": 2, "website": 5}
    monkeypatch.setattr(open_data, "latest_release", release)
    monkeypatch.setattr(open_data, "count_country", counted)
    monkeypatch.setattr(bulk_orders_api, "_counts", {})
    seen = []

    async def limited(who, what, limit, window):
        seen.append((what, limit))
    monkeypatch.setattr(public_count_api, "check_rate_limit_async", limited)
    app = FastAPI()
    app.include_router(public_count_api.router)
    with TestClient(app) as c:
        assert c.get("/public/count?vertical=dentist&country=US&region=TX&city=Austin").json() == {"status": "ready", "total": 7, "phone": 6, "email": 2, "website": 5}
        assert c.get("/public/count?vertical=--&country=US").status_code == 422
        assert c.get("/public/count?vertical=dentist&country=usa").status_code == 422
    assert seen == [("public_count", 120)] * 2


def test_a_visitor_never_starts_a_count_next_to_another_one(monkeypatch):
    import asyncio

    from app.api.prod import bulk_orders_api
    from app.integrations.prod import open_data

    async def release():
        return "test"
    limits, started = [], []
    monkeypatch.setattr(open_data, "latest_release", release)
    monkeypatch.setattr("app.middleware.rate_limit.check_rate_limit", lambda who, what, limit, window: limits.append((who, limit)))
    monkeypatch.setattr(bulk_orders_api.shared_cache, "get_json", lambda key: None)
    monkeypatch.setattr(bulk_orders_api.shared_cache, "set_json", lambda *a: None)
    monkeypatch.setattr(bulk_orders_api, "_counts", {})
    monkeypatch.setattr(bulk_orders_api, "_counting", {})

    async def run():
        let_go = asyncio.Event()

        async def look_up(vertical, country, region, city):
            started.append(city)
            await let_go.wait()
            return {"total": 1}

        def visitor(city):
            return bulk_orders_api._slow("bulk_count", "public", look_up, "dentist", "US", "TX", city, per_hour=10, only_when_idle=True)
        first = asyncio.create_task(bulk_orders_api._slow("bulk_count", "customer-1", look_up, "dentist", "US", "TX", "Austin"))
        await asyncio.sleep(0.1)
        with pytest.raises(HTTPException) as busy:
            await visitor("Dallas")
        second = asyncio.create_task(bulk_orders_api._slow("bulk_count", "customer-2", look_up, "dentist", "US", "TX", "Waco"))
        await asyncio.sleep(0.1)
        let_go.set()
        assert await first == await second == {"total": 1}
        assert busy.value.status_code == 429 and await visitor("Austin") == {"total": 1}  # a known answer needs no count
        await visitor("Dallas")
    asyncio.run(run())
    assert started == ["Austin", "Waco", "Dallas"] and limits == [("customer-1", 60), ("customer-2", 60), ("public", 10)]
