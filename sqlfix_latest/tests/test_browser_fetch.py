"""Chrome impersonation helper, httpx fallback, and proxied robots.txt fetches."""
import asyncio

from app.integrations.prod import browser_fetch as bf
from app.integrations.prod import directory_discovery as dd
from app.integrations.prod import proxy_pool as pp


def test_browser_fetch_falls_back_to_httpx(monkeypatch):
    calls = []

    async def boom(*_a, **_k):
        raise ImportError("missing")

    async def fake_httpx(url, proxy, timeout, follow_redirects):
        calls.append((url, proxy, follow_redirects))
        return {"ok": True, "html": "<html>ok</html>", "status": 200, "headers": {}, "error": None, "method": "httpx"}

    async def public(_url):
        return None

    monkeypatch.setattr(bf, "_curl_cffi_fetch", boom)
    monkeypatch.setattr(bf, "_scrapling_fetch", boom)
    monkeypatch.setattr(bf, "_httpx_fetch", fake_httpx)
    monkeypatch.setattr("app.integrations.prod.net_safety.assert_public_url", public)
    got = asyncio.run(bf.fetch("https://www.yellowpages.com/x", proxy="http://user:s3cret@gate.example:7000"))
    assert got["ok"] is True and got["method"] == "httpx"
    assert calls == [("https://www.yellowpages.com/x", "http://user:s3cret@gate.example:7000", False)]


def test_stealth_fallback_on_just_a_moment(monkeypatch):
    async def challenge(*_a, **_k):
        return {
            "ok": False, "html": "<html><title>Just a moment...</title></html>", "status": 403,
            "headers": {"cf-mitigated": "challenge"}, "error": None, "method": "curl_cffi",
        }

    async def stealth(url, proxy, timeout):
        return {"ok": True, "html": "<html>listing</html>", "status": 200, "headers": {}, "error": None, "method": "stealthy"}

    async def public(_url):
        return None

    monkeypatch.setattr(bf, "_offline_run", lambda: False)
    monkeypatch.setenv("LEADX_STEALTH_BROWSER_FALLBACK", "1")
    monkeypatch.setattr(bf, "_curl_cffi_fetch", challenge)
    monkeypatch.setattr(bf, "_stealth_fetch_sync", lambda url, proxy, timeout: {
        "ok": True, "html": "<html>listing</html>", "status": 200, "headers": {}, "error": None, "method": "stealthy",
    })
    monkeypatch.setattr("app.integrations.prod.net_safety.assert_public_url", public)
    got = asyncio.run(bf.fetch("https://www.yellowpages.com/x", proxy="http://user:s3cret@gate.example:7000"))
    assert got["ok"] is True and got["method"] == "stealthy"


def test_stealth_fallback_skips_when_unavailable(monkeypatch):
    async def challenge(*_a, **_k):
        return {
            "ok": False, "html": "<html><title>Just a moment...</title></html>", "status": 403,
            "headers": {"cf-mitigated": "challenge"}, "error": None, "method": "curl_cffi",
        }

    async def public(_url):
        return None

    monkeypatch.setattr(bf, "_curl_cffi_fetch", challenge)
    monkeypatch.setattr("app.integrations.prod.net_safety.assert_public_url", public)
    got = asyncio.run(bf.fetch("https://www.yellowpages.com/x"))
    assert got["method"] == "curl_cffi"
    assert got["status"] == 403


def test_browser_fetch_redacts_proxy_errors(monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("proxy http://user:s3cret@gate.example:7000 failed")

    async def public(_url):
        return None

    monkeypatch.setattr(bf, "_curl_cffi_fetch", boom)
    monkeypatch.setattr(bf, "_scrapling_fetch", boom)
    monkeypatch.setattr(bf, "_httpx_fetch", boom)
    monkeypatch.setattr("app.integrations.prod.net_safety.assert_public_url", public)
    got = asyncio.run(bf.fetch("https://www.yellowpages.com/x"))
    assert got["ok"] is False
    assert "s3cret" not in (got.get("error") or "")


def test_robots_txt_uses_proxy_and_honors_disallow(monkeypatch):
    dd.reset_state()
    seen = {}

    async def fake_fetch(url, proxy=None, timeout=25.0, follow_redirects=False):
        seen["url"] = url
        seen["proxy"] = proxy
        seen["follow"] = follow_redirects
        return {
            "ok": True,
            "status": 200,
            "html": "User-agent: *\nDisallow: /search\n",
            "headers": {},
            "error": None,
            "method": "curl_cffi",
        }

    monkeypatch.setattr("app.integrations.prod.browser_fetch.fetch", fake_fetch)
    monkeypatch.setenv("LEADX_DIRECTORY_ROBOTS", "respect")
    monkeypatch.setenv("LEADX_DIRECTORY_PROXY", "http://user:s3cret@dir.example:8000")
    monkeypatch.setenv("LEADX_DIRECTORY_MIN_INTERVAL", "0")
    assert asyncio.run(dd.fetch_page("https://www.yellowpages.com/search?q=1")) is None
    assert seen["url"] == "https://www.yellowpages.com/robots.txt"
    assert seen["proxy"] == "http://user:s3cret@dir.example:8000"
    assert seen["follow"] is True
    assert "s3cret" not in pp.redact_proxy(seen["proxy"])


def test_robots_cloudflare_403_does_not_disallow_all(monkeypatch):
    dd.reset_state()
    fetches = []

    async def fake_fetch(url, proxy=None, timeout=25.0, follow_redirects=False):
        fetches.append(url)
        if url.endswith("/robots.txt"):
            return {
                "ok": False,
                "status": 403,
                "html": "Just a moment... challenges.cloudflare.com",
                "headers": {"cf-mitigated": "challenge", "server": "cloudflare"},
                "error": None,
                "method": "curl_cffi",
            }
        return {"ok": True, "status": 200, "html": "<html>ok</html>", "headers": {}, "error": None, "method": "curl_cffi"}

    async def fake_proxy(url, proxy):
        return {"html": "<html><body>listing</body></html>", "ok": True, "status": 200}

    monkeypatch.setattr("app.integrations.prod.browser_fetch.fetch", fake_fetch)
    monkeypatch.setattr(dd, "_proxy_fetch", fake_proxy)
    monkeypatch.setenv("LEADX_DIRECTORY_ROBOTS", "respect")
    monkeypatch.setenv("LEADX_DIRECTORY_PROXY", "http://user:pw@dir.example:8000")
    monkeypatch.setenv("LEADX_DIRECTORY_MIN_INTERVAL", "0")
    html = asyncio.run(dd.fetch_page("https://www.yellowpages.com/houston-tx/dentists"))
    assert html is not None
    assert any(u.endswith("/robots.txt") for u in fetches)
