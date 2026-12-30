"""An order says how far it searched, the saved leads are filled up for what people order, and reuse follows the area."""
import asyncio
from types import SimpleNamespace

from app.integrations.prod import area, bulk_orders, exhaustive_discovery, open_data, routes, schedules


def test_search_lanes_tells_how_many_places_are_left(monkeypatch):
    async def ready():
        return True

    async def places(*_):
        return ["brooklyn", "queens"], [("brooklyn", "11201")]

    async def nothing(*a, **k):
        return []

    async def record(*a, **k):
        return None

    asked: list = []
    monkeypatch.setattr(routes, "search_ready", ready)
    monkeypatch.setattr(open_data, "sub_places", places)
    monkeypatch.setattr(routes, "searxng_url", lambda: "http://search.test")
    monkeypatch.setattr(routes, "_done_searches", lambda *a: set(asked))
    monkeypatch.setattr(routes, "_claim_searches", lambda i, loc, todo, size, limit: todo[:size])
    monkeypatch.setattr(routes, "_pages_read", lambda *a: {})
    monkeypatch.setattr(routes, "_search", nothing)
    monkeypatch.setattr(routes, "_record_global_coverage", record)
    monkeypatch.setattr(routes, "_read_lists", nothing)
    monkeypatch.setattr(routes, "_find_websites", nothing)
    monkeypatch.setattr(routes, "save_to_bank", nothing)
    monkeypatch.setenv("LEADX_SEARCH_BATCH", "10000")
    progress: dict = {}
    asyncio.run(routes.search_lanes("plumber", "US", "NY", "New York", progress=progress))
    assert progress == {"areas": 4, "areas_left": 0}  # the city, two boroughs, one postcode
    monkeypatch.setenv("LEADX_SEARCH_BATCH", "1")
    asyncio.run(routes.search_lanes("plumber", "US", "NY", "New York", progress=progress))
    assert progress["areas_left"] == 4


def test_topup_queues_a_free_sweep_for_what_is_ordered_most(monkeypatch):
    orders = [{"id": "a", "vertical": "hvac", "country": "US", "region": "NY", "city": "New York"},
              {"id": "b", "vertical": "HVAC", "country": "US", "region": "NY", "city": "new york"},
              {"id": "c", "vertical": "dentist", "country": "US", "region": "TX", "city": None}]
    query = SimpleNamespace()
    query.select = query.gte = query.order = query.limit = lambda *a, **k: query
    query.execute = lambda: SimpleNamespace(data=orders)
    queued: list = []
    monkeypatch.setattr(bulk_orders, "_sb", lambda: SimpleNamespace(table=lambda _: query))
    monkeypatch.setattr(bulk_orders, "_next", lambda order, kind, step, **more: queued.append((order["id"], kind, more["free"])))
    asyncio.run(bulk_orders.topup({}))
    assert queued == [("a", "bulk.sweep", True), ("c", "bulk.sweep", True)]


def test_proven_orders_reuse_a_citys_boroughs_under_any_spelling(monkeypatch):
    rows = [{"id": "1", "name": "A", "city": "Brooklyn", "state": "NY", "category": "plumbing"},
            {"id": "2", "name": "B", "city": "Brooklyn", "state": "WI", "category": "plumber"}]

    class Saved:
        def __init__(self):
            self.cities, self.trades = None, None

        def table(self, _):
            return Saved()

        def select(self, *_):
            return self

        def in_(self, column, values):
            if column == "city":
                self.cities = set(values)
            else:
                self.trades = set(values)
            return self

        def neq(self, *_):
            return self

        def eq(self, *_):
            return self

        def limit(self, _):
            return self

        def execute(self):
            found = [r for r in rows if self.cities and r["city"] in self.cities and r["category"] in self.trades]
            return SimpleNamespace(data=found)

    async def resolve(*_):
        return area.Area((40, -75, 41, -73), (), ("new york", "brooklyn"))

    monkeypatch.setattr(area, "resolve", resolve)
    monkeypatch.setattr("app.memory.supabase_client.get_supabase", lambda: Saved())
    got = asyncio.run(exhaustive_discovery._saved_places("plumber", "New York, NY"))
    assert [r["id"] for r in got] == ["1"]


def test_automatic_leads_go_to_the_next_city_only_when_asked(monkeypatch):
    async def near(*_):
        return {"nearby": [{"city": "Round Rock", "region": "TX"}]}

    saved: list = []
    table = SimpleNamespace(update=lambda row: saved.append(row) or SimpleNamespace(eq=lambda *_: SimpleNamespace(execute=lambda: None)))
    monkeypatch.setattr(schedules, "_sb", lambda: SimpleNamespace(table=lambda _: table))
    monkeypatch.setattr(open_data, "more_places", near)
    monkeypatch.setattr(bulk_orders, "get", lambda *_: {"status": "completed", "delivered": 3, "requested": 50})
    row = {"id": "s", "tenant_id": "t", "industry": "dentist", "last_result": {"order_id": "o"}}
    stay = {"country": "US", "region": "TX", "city": "Austin"}
    assert schedules._next_place(row, stay) == ("TX", "Austin") and not saved
    assert schedules._next_place(row, {**stay, "nearby": True}) == ("TX", "Round Rock")
    assert saved[0]["params"]["added"] == [{"region": "TX", "city": "Round Rock"}]
