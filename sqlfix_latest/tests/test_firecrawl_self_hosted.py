"""Self-hosted Firecrawl (FIRECRAWL_API_URL) is a free lane: no key, no paid policy, no credits."""
import asyncio

from app.integrations.prod import enricher, fetch_engine


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_url_helper_accepts_only_http_urls(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_URL", "http://firecrawl:3002/")
    assert enricher.firecrawl_self_hosted_url() == "http://firecrawl:3002"
    monkeypatch.setenv("FIRECRAWL_API_URL", "file:///etc/passwd")
    assert enricher.firecrawl_self_hosted_url() == ""
    monkeypatch.delenv("FIRECRAWL_API_URL")
    assert enricher.firecrawl_self_hosted_url() == ""


def test_last_resort_without_key_is_skipped_for_cloud(monkeypatch):
    monkeypatch.delenv("FIRECRAWL_API_URL", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)
    out = _run(fetch_engine.firecrawl_last_resort("https://a.example/cloud", "js_shell"))
    assert out["skipped"] == "no_key"


def test_last_resort_self_hosted_runs_free_without_key(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_URL", "http://firecrawl:3002")
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEYS", raising=False)

    async def fake(url):
        return {"ok": True, "html": "<html>hi</html>", "markdown": "hi", "url": url}

    monkeypatch.setattr(enricher, "fetch_firecrawl", fake)
    out = _run(fetch_engine.firecrawl_last_resort("https://b.example/selfhosted", "js_shell"))
    assert out["skipped"] is None and out["ok"] and out["cost"] == 0.0
