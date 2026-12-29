"""An order asks every free route on its first page, not only when the map data runs out."""
import asyncio
from types import SimpleNamespace

from app.integrations.prod import bulk_orders, routes


def test_first_page_mixes_every_source_and_keeps_the_map_offset(monkeypatch):
    saved, changes = [], []

    class Query:
        def __getattr__(self, name):
            def call(*args, **kwargs):
                if name == "update":
                    changes.append(args[0])
                return self
            return call

        def execute(self):
            return SimpleNamespace(data=0)

    async def nothing(*a, **k):
        return None

    async def maps_data(*a, offset=0, limit=0, **k):
        rows = [{"id": str(n), "source": "overture", "name": f"Map {n}", "email": "a@b.com"} for n in range(600)]
        rows[0]["phone"] = "+1 (206) 555-0101"
        rows[500]["postcode"] = "98101"
        return rows[offset:offset + limit]

    async def free(*a, **k):
        return [{"id": "r1", "source": "wa_contractors", "name": "Register one", "phone": "206-555-0101", "owner_name": "Jane Roe"},
                {"id": "r2", "source": "wa_contractors", "name": "Map 500 LLC", "address": "1 Main St, Seattle, WA 98101", "owner_name": "Sam Poe"},
                {"id": "o1", "source": "osm", "found_in": ["osm", "nppes"], "name": "Open map one"}]

    monkeypatch.setattr(bulk_orders, "_sb", lambda: SimpleNamespace(rpc=lambda *a: Query(), table=lambda *a: Query()))
    monkeypatch.setattr(bulk_orders, "_refresh_saved", nothing)
    monkeypatch.setattr(bulk_orders, "_used_before", lambda order: 0)
    monkeypatch.setattr(bulk_orders, "country_places", maps_data)
    monkeypatch.setattr(bulk_orders, "_save_items", lambda order, raws: saved.extend(raws))
    monkeypatch.setattr(routes, "free_routes", free)
    order = {"id": "1", "requested": 10, "delivered": 0, "scanned": 0, "vertical": "plumber", "country": "US", "region": "WA",
             "city": None, "require_contact": "any"}
    asyncio.run(bulk_orders._find(order))
    by_id = {r["id"]: r for r in saved}
    assert saved[0]["id"] == "0" and saved[0]["owner_name"] == "Jane Roe" and saved[0]["found_in"] == ["overture", "wa_contractors"]
    assert by_id["500"]["owner_name"] == "Sam Poe" and not {"r1", "r2"} & set(by_id)  # joined, also beyond the first page
    assert saved[-1]["id"] == "o1"  # nothing to reach them by: last
    assert bulk_orders.to_lead(saved[-1], "plumber", "US")["source"] == "osm+nppes"  # every source that knew it is named
    assert changes[-1]["scanned"] == 313 and changes[-1]["source_done"] is False


def test_the_healthcare_register_reads_a_state_as_an_order_names_it(monkeypatch):
    from app.integrations.prod import registries
    asked = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None):
            asked.append(params)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"results": []})

    monkeypatch.setattr(registries.httpx, "AsyncClient", Client)
    asyncio.run(registries.nppes_organizations("dentist", routes.place("US", "US-TX", None)))
    assert asked and asked[0]["state"] == "TX" and "city" not in asked[0]
