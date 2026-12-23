"""Paid keys: every call is counted, a monthly cap switches the key off, and the two map providers read their answers."""
import httpx
import pytest

from app.integrations.prod import data_keys, discovery_sources as ds


def test_a_call_is_counted_and_the_monthly_cap_switches_the_key_off(monkeypatch, fake_supabase):
    from app.integrations.prod import key_pool
    monkeypatch.setattr(key_pool, "get_supabase", lambda: fake_supabase)
    monkeypatch.setattr("app.memory.supabase_client.get_supabase", lambda: fake_supabase)
    monkeypatch.setattr(data_keys, "_from_pool", set())
    monkeypatch.delenv("HUNTER_API_KEY", raising=False)
    key_pool._POOL_EMPTY_UNTIL.clear()
    fake_supabase.store["api_key_pool"] = [{"id": "k", "provider": "hunter", "key_value": "secret", "status": "active",
                                            "credits_used": 0, "monthly_limit": 2, "month_used": 0, "usage_month": None}]
    data_keys.sync_env()
    data_keys.used("hunter")
    data_keys.used("hunter")
    row = fake_supabase.rows("api_key_pool")[0]
    assert (row["credits_used"], row["month_used"], data_keys.over_month(row)) == (2, 2, True)
    import os
    assert "HUNTER_API_KEY" not in os.environ


def test_a_wrong_key_answered_with_200_is_refused(monkeypatch):
    monkeypatch.setattr(data_keys.httpx, "get", lambda *a, **k: httpx.Response(200, json={"status": "auth_failure"}))
    assert data_keys.check_key("neverbounce", "x")["ok"] is False


@pytest.mark.asyncio
async def test_map_providers_read_their_answers_and_do_nothing_without_a_key(monkeypatch):
    monkeypatch.delenv("OUTSCRAPER_API_KEY", raising=False)
    monkeypatch.delenv("DATAFORSEO_AUTH", raising=False)
    assert await ds.outscraper("dentist", "Austin, TX") == [] == await ds.dataforseo("dentist", "Austin, TX")

    async def answer(*a, **k):
        return {"data": [[{"name": "Oak Dental", "phone": "+15124739500", "site": "oak.example", "place_id": "p1", "full_address": "1 Oak St"}]]}
    monkeypatch.setattr(ds, "_request", answer)
    monkeypatch.setattr(data_keys, "used", lambda p: None)
    monkeypatch.setenv("OUTSCRAPER_API_KEY", "k")
    row = (await ds.outscraper("dentist", "Austin, TX"))[0]
    assert (row["name"], row["website"], row["address"], row["source_ids"]) == ("Oak Dental", "https://oak.example", "1 Oak St", {"outscraper": "p1"})
