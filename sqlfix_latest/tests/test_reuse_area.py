"""Saved leads are shared across a city's sub-areas and every spelling of a trade, and late finds still reach a short order."""
import asyncio
from types import SimpleNamespace

from app.integrations.prod import area, bulk_orders, routes
from app.integrations.prod.industry_terms import same_trade


def test_one_trade_has_many_spellings():
    assert {"plumber", "plumbers", "plumbing"} <= set(same_trade("Plumbing"))
    assert {"hvac", "hvac contractor", "heating"} <= set(same_trade("HVAC contractor"))
    assert not set(same_trade("dentist")) & set(same_trade("plumber"))


class _Query:
    def __init__(self, data=()):
        self.data = list(data)

    def __getattr__(self, _):
        return lambda *a, **k: self

    def execute(self):
        return SimpleNamespace(data=self.data)


def _order(**kw):
    return {"id": "1", "vertical": "plumber", "country": "US", "region": "NY", "city": "New York", "requested": 10, "delivered": 0,
            "scanned": 0, "require_contact": "phone", "status": "finding", **kw}


def _fake(monkeypatch, waiting):
    calls, saved = [], []

    def rpc(name, args):
        calls.append((name, args))
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=waiting))

    async def resolve(*_):
        return area.Area((40.0, -75.0, 41.0, -73.0), names=("new york", "brooklyn", "queens"))

    async def nothing(*a, **k):
        return []

    async def done(*a, **k):
        return None

    async def lanes(*a, **k):
        return [], False

    monkeypatch.setattr(bulk_orders, "_sb", lambda: SimpleNamespace(rpc=rpc, table=lambda *a: _Query()))
    monkeypatch.setattr(bulk_orders.area, "resolve", resolve)
    monkeypatch.setattr(bulk_orders, "_refresh_saved", done)
    monkeypatch.setattr(bulk_orders, "_used_before", lambda order: 0)
    monkeypatch.setattr(bulk_orders, "country_places", nothing)
    monkeypatch.setattr(bulk_orders, "_maps_places", nothing)
    monkeypatch.setattr(bulk_orders, "_save_items", lambda order, raws: saved.extend(raws))
    for name in ("free_routes", "paid_connectors", "town_directories"):
        monkeypatch.setattr(routes, name, nothing)
    monkeypatch.setattr(routes, "search_lanes", lanes)
    return calls, saved


def test_saved_leads_are_asked_for_by_sub_area_and_trade(monkeypatch):
    calls, _ = _fake(monkeypatch, waiting=10)
    asyncio.run(bulk_orders._find(_order()))
    args = dict(calls)["leadx_bulk_from_bank"]
    assert "plumbing" in args["p_trades"] and "brooklyn" in args["p_towns"]


def test_town_directories_reach_an_order_that_is_still_short(monkeypatch):
    _, saved = _fake(monkeypatch, waiting=0)

    async def towns(industry, country, region, city, into=None, progress=None):
        into.append({"id": "late", "name": "Late Plumbing", "city": "Brooklyn", "region": "NY"})
        return False

    monkeypatch.setattr(routes, "every_town_directory", towns)
    got = asyncio.run(bulk_orders._find(_order()))
    assert [r["id"] for r in saved] == ["late"] and got["source_done"]


def test_a_boundary_is_retried_then_saved_and_never_looked_up_again(monkeypatch):
    saved, asked = {}, []

    class Table:
        def __init__(self):
            self.key = None

        def select(self, *_):
            return self

        def eq(self, _, key):
            self.key = key
            return self

        def limit(self, _):
            return self

        def upsert(self, row, **_):
            saved[row["key"]] = row
            return self

        def execute(self):
            return SimpleNamespace(data=[saved[self.key]] if self.key in saved else [])

    async def fetch(country, region, city):
        asked.append(city)
        if len(asked) < 3:
            raise RuntimeError("busy")
        return {"boundingbox": ["29.5", "30.1", "-95.8", "-95.0"], "geojson": {}}

    async def inside(_):
        return ["montrose"]

    monkeypatch.setattr("app.memory.supabase_client.get_supabase", lambda: SimpleNamespace(table=lambda _: Table()))
    monkeypatch.setenv("LEADX_AREA_RETRY_SECONDS", "0")
    monkeypatch.setattr(area, "_cache", {})
    monkeypatch.setattr(area, "_fetch", fetch)
    monkeypatch.setattr(area, "_places_inside", inside)
    first = asyncio.run(area.resolve("US", "TX", "Houston"))
    assert len(asked) == 3 and "montrose" in first.names
    area._cache.clear()  # a restart, or another worker
    again = asyncio.run(area.resolve("US", "TX", "Houston"))
    assert len(asked) == 3 and again == first
