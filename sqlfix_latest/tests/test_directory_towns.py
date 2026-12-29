"""Directory category pages: no search key, no closed search address, and whole-state orders read town pages."""
import asyncio
from types import SimpleNamespace

import pytest

from app.integrations.prod import bulk_orders, directory_discovery as dd, routes, web_search
from app.integrations.prod.directory_extract import parse_directory_page

PAGE = """<div class="result"><a class="business-name" href="/lakewood-co/mip/green-1"><span>Green Dental</span></a>
<div class="phones phone primary">(720) 773-7284</div>
<div class="adr"><div class="street-address">13440 West Alameda Parkway</div><div class="locality">Lakewood, CO 80228</div></div></div>"""


def test_seeds_are_category_pages_not_search_pages():
    urls = dd.seeds("Dentists", "Boulder, CO")
    assert "https://www.superpages.com/boulder-co/dentists" in urls and "https://www.yellowpages.com/boulder-co/dentists" in urls
    assert not any("/search?" in u for u in urls)
    assert [dd.category(x) for x in ("plumbing", "lawyer", "bakery", "hvac contractor")] == \
        ["plumbers", "attorneys", "bakeries", "air-conditioning-service-repair"]


def test_a_two_box_address_keeps_its_town():
    rec = parse_directory_page(PAGE, "https://www.superpages.com/boulder-co/dentists")["businesses"][0]
    assert rec["address"] == "13440 West Alameda Parkway, Lakewood, CO 80228"


def test_rows_name_the_directory_not_openstreetmap():
    assert routes._sources({"sources_hit": ["osm", "dir:superpages.com"], "source_ids": {"dir:superpages.com": "1"}}) == ["dir:superpages.com"]
    assert routes._sources({"sources_hit": ["osm"]}) == ["osm"]
    assert routes._sources({"sources_hit": ["osm", "nppes"], "source_ids": {"osm": "n1"}}) == ["osm", "nppes"]


def test_a_state_order_reads_the_directories_of_its_biggest_towns(monkeypatch):
    saved, asked = [], []

    class Query:
        def __getattr__(self, name):
            return lambda *a, **k: self

        def execute(self):
            return SimpleNamespace(data=0)

    async def nothing(*a, **k):
        return None

    async def maps_data(*a, offset=0, limit=0, **k):
        return [{"id": str(n), "source": "overture", "name": f"Map {n}", "city": "Boulder" if n else "Golden"} for n in range(3)]

    async def free(industry, country, region, city, *, only=(), budget=None):
        if not only:
            return []
        asked.append((region, city, only))
        return [{"id": f"d-{city}", "source": "dir:superpages.com", "name": f"Dentist {city}", "city": city, "region": "CO", "phone": "303-555-0100"}]

    monkeypatch.setenv("LEADX_DIRECTORY_TOWNS", "1")
    monkeypatch.setattr(bulk_orders, "_sb", lambda: SimpleNamespace(rpc=lambda *a: Query(), table=lambda *a: Query()))
    monkeypatch.setattr(bulk_orders, "_refresh_saved", nothing)
    monkeypatch.setattr(bulk_orders, "_used_before", lambda order: 0)
    monkeypatch.setattr(bulk_orders, "country_places", maps_data)
    monkeypatch.setattr(bulk_orders, "_save_items", lambda order, raws: saved.extend(raws))
    monkeypatch.setattr(bulk_orders, "_maps_places", lambda *a: nothing())
    monkeypatch.setattr(routes, "free_routes", free)
    monkeypatch.setattr(routes, "paid_connectors", lambda *a: asyncio.sleep(0, []))
    monkeypatch.setattr(routes, "search_lanes", lambda *a: asyncio.sleep(0, ([], False)))
    order = {"id": "1", "requested": 1, "delivered": 0, "scanned": 0, "vertical": "dentist", "country": "US", "region": "CO",
             "city": None, "require_contact": "any"}
    asyncio.run(bulk_orders._find(order))
    assert asked == [("CO", "Boulder", ("directories",))]  # the town the map data has most
    assert "d-Boulder" in {r["id"] for r in saved}


def test_refused_search_engines_are_a_failure_not_an_empty_answer(monkeypatch):
    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"results": [], "unresponsive_engines": [["bing", "blocked"]]})

    monkeypatch.setenv("SEARXNG_URL", "http://searx.test")
    monkeypatch.setattr(web_search.httpx, "AsyncClient", Client)
    with pytest.raises(RuntimeError):
        asyncio.run(routes._search("dentist austin", False))
    assert asyncio.run(web_search.searxng_search("dentist austin")) == []


def test_a_list_page_for_another_town_is_not_used():
    dallas = {"link": "https://www.yellowpages.com/dallas-tx/plumbers", "title": "Plumbers in Dallas, TX", "snippet": ""}
    denver = {"link": "https://www.yellowpages.com/denver-co/plumbers", "title": "Top plumbers", "snippet": ""}
    assert not routes._names_town(dallas, "Denver") and routes._names_town(denver, "Denver") and routes._names_town(dallas, None)
