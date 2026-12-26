"""Bandwidth-saver routing: direct-first, force-proxy domains, and proxied byte limits."""
import asyncio

from app.integrations.prod import browser_fetch as bf
from app.integrations.prod import directory_discovery as dd
from app.integrations.prod import fetch_engine as fe
from app.integrations.prod import proxy_pool as pp


LISTING = "<html><body>" + ("<div class='listing'>Austin Dental</div>" * 40) + "</body></html>"
PROXY = "http://user:s3cret@gate.example:7000"


def setup_function():
    pp.reset_state()
    dd.reset_state()


def teardown_function():
    pp.reset_state()
    dd.reset_state()


def _enable_live_proxy(monkeypatch):
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("LEADX_PROXY_BANDWIDTH_SAVER", "1")
    monkeypatch.setenv("RESIDENTIAL_PROXY_URL", PROXY)
    monkeypatch.delenv("LEADX_DIRECTORY_PROXY", raising=False)
    monkeypatch.delenv("LEADX_RESIDENTIAL_PROXY_URL", raising=False)
    monkeypatch.setenv("LEADX_DIRECTORY_ROBOTS", "ignore")
    monkeypatch.setenv("LEADX_DIRECTORY_MIN_INTERVAL", "0")
    monkeypatch.setattr(dd, "_fetch_offline", lambda: False)


def test_bandwidth_saver_defaults_on_and_force_domains(monkeypatch):
    monkeypatch.delenv("LEADX_PROXY_BANDWIDTH_SAVER", raising=False)
    monkeypatch.delenv("LEADX_PROXY_FORCE_DOMAINS", raising=False)
    assert pp.bandwidth_saver_enabled() is True
    assert pp.use_proxy_first("https://www.yellowpages.com/x") is True
    assert pp.use_proxy_first("https://www.superpages.com/x") is True
    assert pp.use_proxy_first("https://www.dexknows.com/x") is True
    assert pp.use_proxy_first("https://www.hotfrog.com/x") is False
    assert pp.use_proxy_first("https://oakdental.example/") is False
    monkeypatch.setenv("LEADX_PROXY_BANDWIDTH_SAVER", "0")
    assert pp.use_proxy_first("https://www.hotfrog.com/x") is True
    assert pp.should_escalate_to_proxy(403, {}, "", "") is True
    assert pp.should_escalate_to_proxy(429, {}, "", "") is True
    assert pp.should_escalate_to_proxy(503, {}, "", "") is True
    assert pp.should_escalate_to_proxy(200, {}, LISTING, "") is False


def test_hotfrog_direct_success_does_not_touch_proxy(monkeypatch):
    _enable_live_proxy(monkeypatch)
    calls = {"direct": 0, "proxy": 0}

    async def fake_direct(url, proxy=None, timeout=25.0, follow_redirects=False):
        calls["direct"] += 1
        assert proxy is None
        return {"ok": True, "html": LISTING, "status": 200, "headers": {}, "error": None, "method": "curl_cffi"}

    async def fake_proxy(url, proxy):
        calls["proxy"] += 1
        return {"ok": True, "html": LISTING, "status": 200}

    monkeypatch.setattr("app.integrations.prod.browser_fetch.fetch", fake_direct)
    monkeypatch.setattr(dd, "_proxy_fetch", fake_proxy)
    html = asyncio.run(dd.fetch_page("https://www.hotfrog.com/company/austin-dental"))
    assert html == LISTING
    assert calls["direct"] == 1
    assert calls["proxy"] == 0


def test_force_domains_use_residential_proxy_immediately(monkeypatch):
    _enable_live_proxy(monkeypatch)
    seen = []

    async def fake_direct(url, proxy=None, timeout=25.0, follow_redirects=False):
        seen.append(("direct", url, proxy))
        return {"ok": True, "html": LISTING, "status": 200, "headers": {}, "error": None, "method": "curl_cffi"}

    async def fake_proxy(url, proxy):
        seen.append(("proxy", url, proxy))
        return {"ok": True, "html": LISTING, "status": 200}

    monkeypatch.setattr("app.integrations.prod.browser_fetch.fetch", fake_direct)
    monkeypatch.setattr(dd, "_proxy_fetch", fake_proxy)
    for host in ("yellowpages.com", "superpages.com", "dexknows.com"):
        dd.reset_state()
        seen.clear()
        html = asyncio.run(dd.fetch_page(f"https://www.{host}/austin-tx/dentists"))
        assert html == LISTING
        assert seen == [("proxy", f"https://www.{host}/austin-tx/dentists", PROXY)]


def test_direct_403_retries_via_residential_proxy(monkeypatch):
    _enable_live_proxy(monkeypatch)
    calls = {"direct": 0, "proxy": 0}

    async def fake_direct(url, proxy=None, timeout=25.0, follow_redirects=False):
        calls["direct"] += 1
        return {
            "ok": False, "html": "forbidden", "status": 403,
            "headers": {"server": "cloudflare"}, "error": None, "method": "curl_cffi",
        }

    async def fake_proxy(url, proxy):
        calls["proxy"] += 1
        assert proxy == PROXY
        return {"ok": True, "html": LISTING, "status": 200}

    monkeypatch.setattr("app.integrations.prod.browser_fetch.fetch", fake_direct)
    monkeypatch.setattr(dd, "_proxy_fetch", fake_proxy)
    html = asyncio.run(dd.fetch_page("https://www.hotfrog.com/company/blocked-dental"))
    assert html == LISTING
    assert calls["direct"] == 1
    assert calls["proxy"] == 1


def test_enrichment_direct_200_skips_proxy_and_403_escalates(monkeypatch):
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("LEADX_PROXY_BANDWIDTH_SAVER", "1")
    monkeypatch.setenv("RESIDENTIAL_PROXY_URL", PROXY)
    fetches = []

    async def fake_fetch(url, proxy=None, timeout=25.0, follow_redirects=False):
        fetches.append(proxy)
        if proxy:
            return {"ok": True, "html": LISTING, "status": 200, "headers": {}, "error": None, "method": "curl_cffi"}
        if "blocked" in url:
            return {"ok": False, "html": "nope", "status": 403, "headers": {}, "error": None, "method": "curl_cffi"}
        return {"ok": True, "html": LISTING, "status": 200, "headers": {}, "error": None, "method": "curl_cffi"}

    monkeypatch.setattr(bf, "fetch", fake_fetch)
    ok = asyncio.run(bf.fetch_for_url("https://oakdental.example/"))
    assert ok["ok"] is True and fetches == [None]
    fetches.clear()
    recovered = asyncio.run(bf.fetch_for_url("https://blocked.example/"))
    assert recovered["ok"] is True and fetches == [None, PROXY]


def test_fetch_engine_escalates_blocked_business_site(monkeypatch):
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("LEADX_PROXY_BANDWIDTH_SAVER", "1")
    monkeypatch.setenv("RESIDENTIAL_PROXY_URL", PROXY)

    class Resp:
        status_code = 403
        text = "forbidden"
        headers = {"server": "cloudflare"}
        url = "https://oakdental.example/"

    async def fake_safe_get(url, timeout=20.0, headers=None):
        return Resp(), None

    async def fake_fetch_for_url(url, timeout=25.0, follow_redirects=False):
        return {"ok": True, "html": LISTING, "status": 200, "headers": {}, "error": None, "method": "curl_cffi"}

    monkeypatch.setattr(fe, "safe_get", fake_safe_get)
    monkeypatch.setattr("app.integrations.prod.browser_fetch.fetch_for_url", fake_fetch_for_url)
    engine = fe.Engine()
    got = asyncio.run(engine._direct("https://oakdental.example/", 10))
    assert got["status"] == 200 and got["html"] == LISTING


def test_proxied_fetch_sends_accept_encoding_and_caps_bytes(monkeypatch):
    captured = {}

    class FakeResp:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}
        charset = "utf-8"
        encoding = "utf-8"
        text = "x" * 100

        async def aiter_content(self):
            yield b"a" * 80_000

        async def aiter_bytes(self):
            yield b"a" * 80_000

        async def aclose(self):
            return None

    class FakeStream:
        async def __aenter__(self):
            return FakeResp()

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, **kwargs):
            captured["headers"] = kwargs.get("headers") or {}
            captured["proxy"] = kwargs.get("proxy")
            return FakeStream()

        async def get(self, url, **kwargs):
            captured["headers"] = kwargs.get("headers") or {}
            return FakeResp()

    async def public(_url):
        return None

    monkeypatch.setenv("LEADX_PROXY_MAX_BYTES", "64000")
    monkeypatch.setattr("app.integrations.prod.net_safety.assert_public_url", public)
    monkeypatch.setattr("curl_cffi.requests.AsyncSession", FakeSession)
    got = asyncio.run(bf.fetch("https://www.yellowpages.com/x", proxy=PROXY))
    assert captured["headers"].get("Accept-Encoding") == "gzip, deflate, br"
    assert captured["proxy"] == PROXY
    assert got["ok"] is True
    assert len(got["html"].encode("utf-8")) <= 64000


def test_proxied_fetch_skips_binary_assets(monkeypatch):
    class FakeResp:
        status_code = 200
        headers = {"content-type": "application/pdf"}
        charset = "utf-8"

        async def aiter_content(self):
            yield b"%PDF-fake"

        async def aclose(self):
            return None

    class FakeStream:
        async def __aenter__(self):
            return FakeResp()

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, **kwargs):
            return FakeStream()

    async def public(_url):
        return None

    monkeypatch.setattr("app.integrations.prod.net_safety.assert_public_url", public)
    monkeypatch.setattr("curl_cffi.requests.AsyncSession", FakeSession)
    skipped = asyncio.run(bf.fetch("https://cdn.example/brochure.pdf", proxy=PROXY))
    assert skipped["ok"] is False and skipped["error"] == "binary_skipped"
    typed = asyncio.run(bf.fetch("https://cdn.example/file", proxy=PROXY))
    assert typed["ok"] is False and typed["error"] == "binary_skipped"
