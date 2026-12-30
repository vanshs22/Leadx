"""An order for a city covers all of it: by shape, and by searching every town and postcode inside."""
import asyncio

from app.integrations.prod import area as area_shapes
from app.integrations.prod import bulk_orders, city_records, key_pool, open_data, routes
from app.integrations.prod import exhaustive_discovery as maps

# A 10x10 square with a hole in the middle, as (lon, lat).
SHAPE = area_shapes.Area((0.0, 0.0, 10.0, 10.0), (((0, 0), (10, 0), (10, 10), (0, 10), (0, 0)),
                                                 ((4, 4), (6, 4), (6, 6), (4, 6), (4, 4))), ("new york", "astoria"))


def test_a_city_is_its_shape_not_the_text_of_an_address():
    assert SHAPE.contains(2, 2) and not SHAPE.contains(5, 5) and not SHAPE.contains(2, 11)
    assert SHAPE.has({"address": "1 Main St, Astoria, NY 11102"}) and SHAPE.has({"lat": "2", "lon": "2", "city": "Anywhere"})
    assert not SHAPE.has({"address": "12 Astoria Road, Albany, NY"})


def test_the_database_test_agrees_with_the_python_one():
    import duckdb
    points = [(x + 0.5, y + 0.5) for x in range(-1, 11) for y in range(-1, 11)]
    values = ", ".join(f"({x}, {y})" for x, y in points)
    inside = set(duckdb.sql(f"SELECT x, y FROM (VALUES {values}) t(x, y) WHERE {SHAPE.sql('x', 'y')}").fetchall())
    assert {(float(x), float(y)) for x, y in inside} == {(x, y) for x, y in points if SHAPE.contains(y, x)}


def test_plural_trades_and_names_find_the_same_businesses():
    assert open_data.taxonomy_terms("plumbers") == open_data.taxonomy_terms("plumber") == ["plumb"]
    where, args = open_data._country_where("plumbers", "US", "NY", "New York", "any", SHAPE)
    assert "%plumb%" in args and "locality" not in where


def test_new_york_licence_lists_cover_all_five_boroughs(monkeypatch):
    async def rows(client, host, dataset, **query):
        return [{"business_name": "A Plumbing", "bin": "4000001", "business_zip_code": "11102", "business_phone_number": "7185550100",
                 "first_name": "Ana", "last_name": "Diaz"},
                {"business_name": "Out Of Town", "bin": "1000001"}, {"business_name": "No Building", "license_business_city": "Albany"},
                {"business_name": "Zip Only", "business_zip_code": "10451"}]

    monkeypatch.setattr(city_records, "_get", rows)
    got = asyncio.run(city_records._new_york_city_plumbers(None, "plumbers", "New York", "10"))
    assert [r["name"] for r in got] == ["A Plumbing", "Out Of Town", "No Building", "Zip Only"] and got[0]["owner_name"] == "Ana Diaz"
    assert got[3]["city"] == "Bronx" and "bronx" in area_shapes._names("New York", ["the bronx"])
    assert [r["city"] for r in asyncio.run(city_records._new_york_city_plumbers(None, "plumber", "Queens", "10"))] == ["Queens", "Albany"]
    assert city_records._BOROUGHS["new york"] == city_records._ALL_BOROUGHS


def test_every_town_and_postcode_is_listed_from_the_map_data(monkeypatch):
    async def release():
        return "2026-01-01.0"

    async def resolve(*a):
        return SHAPE

    monkeypatch.setattr(open_data, "live_calls_allowed", lambda: True)
    monkeypatch.setattr(open_data, "latest_release", release)
    monkeypatch.setattr(area_shapes, "resolve", resolve)
    monkeypatch.setattr(open_data, "_country_sql", lambda *a: [("queens", "11102", 9, 40), ("queens", "11103", 0, 12), ("new york", "1OOO1", 0, 5)])
    towns, zips = asyncio.run(open_data.sub_places("plumber", "US", "NY", "New York"))
    assert towns == ["Astoria", "Queens"] and zips == [("Queens", "11102"), ("Queens", "11103")]
    assert asyncio.run(open_data.sub_places("plumber", "US")) == ([], [])


def test_the_searches_go_on_to_every_sub_place(monkeypatch):
    searched = []

    async def spots(*a):
        return ["Astoria"], [("Queens", "11102")]

    paid_for = []

    async def search(q, paid=True):
        searched.append(q)
        if paid:
            paid_for.append(q)
        return [{"title": "Pipe Pros", "snippet": "Astoria plumber 718 555 0100", "link": "https://pipepros.example"}] if "Astoria" in q else []

    async def nothing(*a, **k):
        return []

    monkeypatch.setattr(open_data, "sub_places", spots)
    monkeypatch.setenv("SEARXNG_URL", "http://searxng:8080")
    monkeypatch.setenv("LEADX_SEARCH_BATCH", "50")
    monkeypatch.setattr(routes, "_done_searches", lambda *a: {q.lower() for q in searched})
    monkeypatch.setattr(routes, "_claim_searches", lambda industry, location, todo, size, limit: todo[:size])
    for name, fake in (("_record_global_coverage", nothing), ("save_to_bank", nothing), ("_read_lists", nothing), ("_search", search)):
        monkeypatch.setattr(routes, name, fake)
    monkeypatch.setattr(routes, "lanes_by_search", lambda: {("yelp.com", 'site:{domain} "{industry}" "{location}"'): ["l"]})
    found, _ = asyncio.run(routes.search_lanes("plumber", "US", "NY", "New York"))
    assert '"plumber" "Astoria, NY"' in searched and 'site:facebook.com "plumber" "Queens, NY 11102"' in searched
    assert [r["city"] for r in found][:1] == ["Astoria"]  # a result naming the sub-place is not thrown out
    assert paid_for == ['site:yelp.com "plumber" "New York, NY"']  # the sweep never costs a paid search


def test_directories_are_read_town_by_town_until_none_is_left(monkeypatch):
    read: set = set()

    async def spots(*a):
        return ["Astoria", "Flushing", "Jamaica"], []

    async def directories(industry, country, region, towns, **_):
        read.update(f"{t}, {region}".lower() for t in towns)

    monkeypatch.setattr(open_data, "sub_places", spots)
    monkeypatch.setenv("LEADX_DIRECTORY_TOWNS", "2")
    monkeypatch.setattr(routes, "town_directories", directories)
    monkeypatch.setattr(routes, "_places_read", lambda *a: set(read))
    args = ("plumber", "US", "NY", "New York")
    assert asyncio.run(routes.every_town_directory(*args)) is True
    assert asyncio.run(routes.every_town_directory(*args)) is False and len(read) == 3


def test_paid_map_searches_cover_postcodes_and_stop_at_the_order_budget(monkeypatch):
    asked = []

    async def yes(provider):
        return True

    async def spots(*a):
        return [], [("Queens", "11102"), ("Queens", "11103"), ("Queens", "11104")]

    async def search(vertical, location, queries, max_calls=None, country=None):
        asked.append((location, max_calls))
        return maps.RouteBatch([], contract={"calls": min(3, max_calls)})

    async def record(*a, **k):
        asked.append(("spent", k["calls"]))

    monkeypatch.setattr(key_pool, "has_key", yes)
    monkeypatch.setattr(open_data, "sub_places", spots)
    monkeypatch.setattr(maps, "serper_maps_exhaustive", search)
    monkeypatch.setattr(maps, "_record_global_coverage", record)
    monkeypatch.setattr(bulk_orders, "_spent", lambda key: 2)
    order = {"id": "o", "vertical": "plumber", "country": "US", "region": "NY", "city": "New York", "requested": 40}
    asyncio.run(bulk_orders._maps_places(order, 40))
    assert asked == [("New York, NY, Usa", 6), ("Queens, NY 11102, Usa", 3), ("spent", 6)]


def test_a_city_name_shared_by_several_states_is_not_guessed(monkeypatch):
    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params):
            return type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: [{"addresstype": "city"}, {"addresstype": "city"}]})()

    monkeypatch.setattr(area_shapes, "live_calls_allowed", lambda: True)
    monkeypatch.setattr(area_shapes.egress, "client", lambda **k: Client())
    monkeypatch.setattr("app.integrations.prod.discovery_runtime.assert_provider_allowed", lambda name: None)
    assert asyncio.run(area_shapes._fetch("US", None, "Springfield")) is None
    assert asyncio.run(area_shapes._fetch("US", "IL", "Springfield")) == {"addresstype": "city"}


def test_a_business_found_without_a_website_is_given_its_own(monkeypatch):
    async def find(name, city="", phone=""):
        return {"website": "https://pipepros.com"} if name == "Pipe Pros" else None

    monkeypatch.setattr("app.integrations.prod.geonix_client.live_calls_allowed", lambda: True)
    monkeypatch.setattr("app.integrations.prod.website_finder.find_website", find)
    rows = [{"name": "Pipe Pros", "website": None}, {"name": "Nobody", "website": None}, {"name": "Has One", "website": "https://a.example"}]
    asyncio.run(routes._find_websites(rows))
    assert [r["website"] for r in rows] == ["https://pipepros.com", None, "https://a.example"]


def test_the_address_a_licence_holder_filed_is_kept():
    gmail = {"id": "nycdob:1", "name": "Ideal Plumbing", "source": "city_records", **city_records._filed("JSmith77@Gmail.com")}
    assert "website" not in gmail and bulk_orders.to_lead(gmail, "plumber", "US")["email"] == "jsmith77@gmail.com"
    own = city_records._filed("office@kordun.nyc")
    assert own["website"] == "https://kordun.nyc" and bulk_orders.to_lead({"id": "2", "name": "Kordun Corp", **own}, "plumber", "US")["email"] == "office@kordun.nyc"
    # The same address found by a search, not filed by the business, is still not trusted.
    assert bulk_orders.to_lead({"id": "3", "name": "Ideal Plumbing", "email": "jsmith77@gmail.com"}, "plumber", "US")["email"] is None
    joined = bulk_orders._join([{"id": "m", "name": "Ideal Plumbing", "phone": "7185550100", "source": "overture"}], [{**gmail, "phone": "7185550100"}])
    assert bulk_orders.to_lead(joined[0], "plumber", "US")["email"] == "jsmith77@gmail.com"
