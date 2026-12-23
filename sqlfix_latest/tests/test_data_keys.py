"""A provider key added on the admin screen is used, a server key wins, and switching it off removes it."""
import os

from app.integrations.prod import data_keys


def test_pool_keys_come_and_go_and_server_keys_win(monkeypatch, fake_supabase):
    monkeypatch.setattr("app.memory.supabase_client.get_supabase", lambda: fake_supabase)
    monkeypatch.setenv("PROSPEO_API_KEY", "from-server")
    monkeypatch.delenv("HUNTER_API_KEY", raising=False)
    monkeypatch.setattr(data_keys, "_from_pool", set())
    fake_supabase.store["api_key_pool"] = [{"provider": p, "key_value": "from-pool", "status": "active"} for p in ("hunter", "prospeo")]
    data_keys.sync_env()
    assert (os.environ["HUNTER_API_KEY"], os.environ["PROSPEO_API_KEY"]) == ("from-pool", "from-server")
    fake_supabase.store["api_key_pool"][0]["status"] = "disabled"
    data_keys.sync_env()
    assert "HUNTER_API_KEY" not in os.environ
