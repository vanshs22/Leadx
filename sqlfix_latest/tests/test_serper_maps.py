"""Serper Maps: paid calls stay few, a bad key is swapped out, places are read correctly. No network."""
import asyncio

import httpx
import pytest

from app.integrations.prod import exhaustive_discovery as maps
from app.integrations.prod import key_pool


async def _nothing_saved(vertical, location):
    return []


def _serper(monkeypatch, handler, keys=("k1", "k2")):
    seen: list[dict] = []
    dead: set[str] = set()
    real = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        import json
        seen.append({"key": request.headers["X-API-KEY"], **json.loads(request.content)})
        return handler(seen[-1])

    async def active(provider):
        for k in keys:
            if k not in dead:
                return k, None
        raise key_pool.KeyPoolExhausted(provider)

    async def exhaust(provider, key, error=""):
        dead.add(key)

    async def nothing(*a, **k):
        return None

    monkeypatch.setattr(maps.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(key_pool, "get_active_key", active)
    monkeypatch.setattr(key_pool, "mark_exhausted", exhaust)
    monkeypatch.setattr(key_pool, "increment_usage", nothing)
    monkeypatch.setattr(maps, "_record_global_coverage", nothing)
    monkeypatch.setattr(maps, "_saved_places", _nothing_saved)
    monkeypatch.setattr(maps, "_pages_bought", _no_pages)
    monkeypatch.setattr(maps.asyncio, "sleep", nothing)
    monkeypatch.delenv("LOCAL_VALIDATION_MODE", raising=False)
    monkeypatch.delenv("NO_NETWORK", raising=False)
    return seen


async def _no_pages(*a):
    return 0


def test_a_search_cut_short_carries_on_from_the_next_page(monkeypatch):
    seen = _serper(monkeypatch, _pages)

    async def two(*a):
        return 2

    monkeypatch.setattr(maps, "_pages_bought", two)
    asyncio.run(maps.serper_maps_exhaustive("gym", "Jersey City NJ", ["gym"], max_calls=1))
    assert [r["page"] for r in seen] == [3]


def _place(n):
    return {"title": f"Shop {n}", "address": f"{n} Main St, Hoboken, NJ 07030", "placeId": f"p{n}"}


def _pages(sent):
    return httpx.Response(200, json={"places": [_place(sent["page"])] if sent["page"] <= 3 else []})


def _run(**kw):
    return asyncio.run(maps.serper_maps_exhaustive("gym", "Jersey City NJ", ["gym", "Gym", "fitness"], **kw))


def test_plain_terms_pages_until_nothing_new_and_address_wins(monkeypatch):
    seen = _serper(monkeypatch, _pages)
    rows = _run()
    assert [r["q"] for r in seen] == ["Gym Jersey City NJ"] * 4 + ["fitness Jersey City NJ"]
    assert "location" not in seen[0] and "gl" not in seen[0]  # no country given: none guessed
    assert [(r["city"], r["state"], r["business_status"]) for r in rows] == [("Hoboken", "NJ", None)] * 3
    assert rows.contract["calls"] == 5


def test_call_budget_is_kept(monkeypatch):
    seen = _serper(monkeypatch, _pages)
    _run(max_calls=2)
    assert len(seen) == 2


def test_rejected_key_is_taken_out_and_server_error_retried(monkeypatch):
    answers = iter([httpx.Response(403), httpx.Response(500), httpx.Response(200, json={"places": []})])
    seen = _serper(monkeypatch, lambda sent: next(answers))
    asyncio.run(maps.serper_maps_exhaustive("gym", "Hoboken NJ", ["gym"]))
    assert [r["key"] for r in seen] == ["k1", "k2", "k2"]


@pytest.mark.parametrize("address,location,expected", [
    ("12 Hill Rd, Bandra West, Mumbai, Maharashtra 400050, India", "Pune, India", ("Mumbai", "Maharashtra")),
    ("Near the station", "Pune, India", ("Pune", None)),
])
def test_city_and_state_from_the_address(address, location, expected):
    assert maps._city_state(address, location) == expected


def test_number_without_plus_is_read_by_country():
    lead = maps._normalize({"title": "Asha Salon", "phoneNumber": "098765 43210"}, "salon", "Pune, India", "maps_serper")
    assert lead["phone_e164"] == "+919876543210"


def test_a_recent_search_costs_nothing_and_returns_saved_places(monkeypatch):
    seen = _serper(monkeypatch, _pages)

    async def saved(vertical, location):
        return [{"name": "Kept", "fingerprint": "k"}]

    async def recent(*a):
        return True

    monkeypatch.setattr(maps, "_saved_places", saved)
    monkeypatch.setattr(maps, "_searched_recently", recent)
    assert [r["name"] for r in _run()] == ["Kept"] and not seen


def test_list_order_top_up_keeps_address_and_search(monkeypatch):
    from app.integrations.prod import bulk_orders as bo
    asked = {}

    async def has_key(provider):
        return True

    async def places(vertical, location, queries, max_calls=None, country=None):
        asked.update(location=location, max_calls=max_calls, country=country)
        return [maps._normalize({"title": "Asha Dental", "phoneNumber": "098765 43210", "address": "4 MG Road, Pune, Maharashtra 411001"},
                                vertical, location, "maps_serper", country)]

    monkeypatch.setattr(key_pool, "has_key", has_key)
    monkeypatch.setattr(maps, "serper_maps_exhaustive", places)
    (raw,) = asyncio.run(bo._maps_places({"id": "o", "vertical": "dentist", "country": "IN", "region": None, "city": "Pune"}, 35))
    assert asked == {"location": "Pune, India", "max_calls": 8, "country": "IN"}
    lead = bo.to_lead(raw, "dentist", "IN")
    assert lead["phone_e164"] == "+919876543210" and lead["address"] == "4 MG Road, Pune, Maharashtra 411001"
    assert lead["raw_data"]["searched"] == "pune, india" and lead["source"] == "maps_serper"


def test_only_a_vanished_website_counts_as_gone(monkeypatch):
    from types import SimpleNamespace
    from app.integrations.prod import bulk_orders as bo, net_safety
    answers = {"a": (None, "blocked:dns_failure"), "b": (SimpleNamespace(status_code=404), None),
               "c": (None, "ConnectTimeout: "), "d": (SimpleNamespace(status_code=403), None), "e": (SimpleNamespace(status_code=200), None)}

    async def safe_get(url, **kwargs):
        return answers[url]

    monkeypatch.setattr(net_safety, "safe_get", safe_get)
    assert [asyncio.run(bo._website_gone(u)) for u in answers] == [True, True, False, False, False]


def test_maps_top_up_keeps_to_the_ordered_place():
    from app.integrations.prod import bulk_orders as bo
    near = {"city": "Hoboken", "state": "NJ", "address": "1 Main St, Hoboken, NJ 07030"}
    assert bo._inside({"country": "US", "city": "hoboken"}, near)
    assert not bo._inside({"country": "US", "city": "Newark"}, near)
    assert bo._inside({"country": "US", "region": "US-NJ"}, near)
    assert not bo._inside({"country": "US", "region": "NY"}, near)
