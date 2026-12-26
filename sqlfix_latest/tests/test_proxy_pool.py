"""Optional proxy rotator: rotation, cooldown, and direct fallback."""
import asyncio
import json

from app.integrations.prod import proxy_pool as pp


def setup_function():
    pp.reset_state()


def teardown_function():
    pp.reset_state()


def test_unconfigured_returns_no_proxy(monkeypatch):
    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.delenv("RESIDENTIAL_PROXY_URL", raising=False)
    monkeypatch.delenv("LEADX_RESIDENTIAL_PROXY_URL", raising=False)
    monkeypatch.delenv("LEADX_DIRECTORY_PROXY", raising=False)
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("LEADX_PROXY_AUTOSTART", "0")
    assert pp.next_proxy("https://www.yellowpages.com/x") is None
    assert pp.proxy_for_url("https://example.com/") is None


def test_pytest_keeps_direct_path_even_when_pool_is_configured(monkeypatch, tmp_path):
    path = tmp_path / "clean.txt"
    path.write_text("http://1.1.1.1:8080\nhttp://2.2.2.2:8080\n")
    monkeypatch.setenv("PROXY_POOL_FILE", str(path))
    monkeypatch.delenv("LEADX_PROXY_ROTATION_IN_TESTS", raising=False)
    monkeypatch.delenv("LOCAL_VALIDATION_MODE", raising=False)
    assert pp.proxy_for_url("https://www.yellowpages.com/x") is None


def test_rotates_clean_proxies_from_file(monkeypatch, tmp_path):
    path = tmp_path / "clean.txt"
    path.write_text("http://1.1.1.1:8080\nhttp://2.2.2.2:8080\n")
    monkeypatch.setenv("PROXY_POOL_FILE", str(path))
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    first = pp.next_proxy("https://www.yellowpages.com/a")
    second = pp.next_proxy("https://www.yellowpages.com/b")
    third = pp.next_proxy("https://www.yellowpages.com/c")
    assert {first, second} == {"http://1.1.1.1:8080", "http://2.2.2.2:8080"}
    assert third == first


def test_unhealthy_proxy_is_cooled_down_and_skipped(monkeypatch, tmp_path):
    path = tmp_path / "clean.jsonl"
    path.write_text(
        json.dumps({"addr": "http://1.1.1.1:8080", "score": 90, "status": "clean"}) + "\n"
        + json.dumps({"addr": "http://2.2.2.2:8080", "score": 80, "status": "clean"}) + "\n"
        + json.dumps({"addr": "http://3.3.3.3:8080", "score": 10, "status": "clean"}) + "\n"
        + json.dumps({"addr": "http://4.4.4.4:8080", "score": 99, "status": "dirty"}) + "\n"
    )
    monkeypatch.setenv("PROXY_POOL_FILE", str(path))
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("PROXY_POOL_COOLDOWN", "60")
    first = pp.next_proxy("https://example.com/")
    pp.mark_unhealthy(first, "timeout")
    nxt = pp.next_proxy("https://example.com/")
    assert first != nxt
    assert nxt in {"http://1.1.1.1:8080", "http://2.2.2.2:8080"}
    assert "http://3.3.3.3:8080" not in pp._pool  # below min_score
    assert "http://4.4.4.4:8080" not in pp._pool  # dirty


def test_empty_or_missing_file_falls_back_to_direct(monkeypatch, tmp_path):
    missing = tmp_path / "missing.txt"
    monkeypatch.setenv("PROXY_POOL_FILE", str(missing))
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    assert pp.next_proxy("https://example.com/") is None
    empty = tmp_path / "clean.txt"
    empty.write_text("")
    pp.reset_state()
    monkeypatch.setenv("PROXY_POOL_FILE", str(empty))
    assert pp.next_proxy("https://example.com/") is None


def test_unreachable_pool_url_falls_back_to_direct(monkeypatch):
    monkeypatch.setenv("PROXY_POOL_URL", "http://127.0.0.1:1/proxies")
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    pp.load_now()
    assert pp.next_proxy("https://example.com/") is None


def test_internal_and_api_hosts_are_never_proxied(monkeypatch, tmp_path):
    path = tmp_path / "clean.txt"
    path.write_text("http://1.1.1.1:8080\n")
    monkeypatch.setenv("PROXY_POOL_FILE", str(path))
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    assert pp.proxy_for_url("http://searxng:8080/search") is None
    assert pp.proxy_for_url("http://127.0.0.1:8099/proxies") is None
    assert pp.proxy_for_url("https://xyz.supabase.co/rest/v1/leads") is None
    assert pp.proxy_for_url("https://api.stripe.com/v1/charges") is None
    assert pp.proxy_for_url("https://google.serper.dev/search") is None
    assert pp.proxy_for_url("https://www.yellowpages.com/search") == "http://1.1.1.1:8080"


def test_first_url_request_loads_pool_before_choosing_direct(monkeypatch):
    monkeypatch.setenv("PROXY_POOL_URL", "http://pool.test/proxies")
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("LEADX_PROXY_AUTOSTART", "0")
    calls = {"n": 0}

    def fake_fetch(url, timeout=5.0):
        calls["n"] += 1
        assert "pool.test" in url
        return ["http://8.8.8.8:8080"]

    monkeypatch.setattr(pp, "_fetch_url", fake_fetch)
    assert pp._pool == []
    assert pp.next_proxy("https://www.yellowpages.com/x") == "http://8.8.8.8:8080"
    assert calls["n"] == 1


def test_first_async_url_request_does_not_race_empty_pool(monkeypatch):
    monkeypatch.setenv("PROXY_POOL_URL", "http://pool.test/proxies")
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("LEADX_PROXY_AUTOSTART", "0")
    monkeypatch.setattr(pp, "_fetch_url", lambda url, timeout=5.0: ["http://9.9.9.9:8080"])

    async def go():
        return pp.next_proxy("https://www.yellowpages.com/x")

    assert asyncio.run(go()) == "http://9.9.9.9:8080"


def test_periodic_refresh_stays_non_blocking_after_first_load(monkeypatch):
    monkeypatch.setenv("PROXY_POOL_URL", "http://pool.test/proxies")
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("LEADX_PROXY_AUTOSTART", "0")
    monkeypatch.setattr(pp, "_fetch_url", lambda url, timeout=5.0: ["http://8.8.8.8:8080"])
    monkeypatch.setattr(pp, "_ttl", lambda: 5.0)
    assert pp.next_proxy("https://example.com/") == "http://8.8.8.8:8080"
    pp._loaded_at = 1.0

    async def slow_refresh():
        await asyncio.sleep(2)
        return list(pp._pool)

    monkeypatch.setattr(pp, "refresh", slow_refresh)

    async def go():
        t0 = asyncio.get_running_loop().time()
        got = pp.next_proxy("https://example.com/")
        return got, asyncio.get_running_loop().time() - t0

    got, elapsed = asyncio.run(go())
    assert got == "http://8.8.8.8:8080"
    assert elapsed < 0.5


def test_unreachable_first_url_load_is_bounded_and_falls_back(monkeypatch):
    monkeypatch.setenv("PROXY_POOL_URL", "http://127.0.0.1:1/proxies")
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("LEADX_PROXY_AUTOSTART", "0")
    monkeypatch.setenv("PROXY_POOL_LOAD_TIMEOUT", "0.5")
    import time
    t0 = time.time()
    assert pp.next_proxy("https://example.com/") is None
    assert time.time() - t0 < 3.0


def test_local_validation_mode_keeps_direct_path(monkeypatch, tmp_path):
    path = tmp_path / "clean.txt"
    path.write_text("http://1.1.1.1:8080\n")
    monkeypatch.setenv("PROXY_POOL_FILE", str(path))
    monkeypatch.delenv("LEADX_PROXY_ROTATION_IN_TESTS", raising=False)
    monkeypatch.setenv("LOCAL_VALIDATION_MODE", "1")
    assert pp.proxy_for_url("https://www.yellowpages.com/x") is None


def test_authenticated_proxy_urls_keep_credentials_and_redact_logs(monkeypatch, tmp_path):
    path = tmp_path / "paid.txt"
    path.write_text("http://user:s3cret@8.8.8.8:8080\nhttp://acct:p%40ss@9.9.9.9:8080\n")
    monkeypatch.setenv("PROXY_POOL_FILE", str(path))
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    first = pp.next_proxy("https://www.yellowpages.com/a")
    second = pp.next_proxy("https://www.yellowpages.com/b")
    assert {first, second} == {
        "http://user:s3cret@8.8.8.8:8080",
        "http://acct:p%40ss@9.9.9.9:8080",
    }
    redacted = pp.redact_proxy(first)
    assert "s3cret" not in redacted and "user" not in redacted
    assert redacted == "http://***:***@8.8.8.8:8080"
    leaked = pp.redact_text("proxy error http://user:s3cret@8.8.8.8:8080 timed out")
    assert "s3cret" not in leaked and "***:***@8.8.8.8:8080" in leaked
    socks = pp.normalize_proxy_url("socks5://alice:pw@4.4.4.4:1080")
    if socks:
        assert socks == "socks5://alice:pw@4.4.4.4:1080"
        assert "pw" not in pp.redact_proxy(socks)


def test_directory_proxy_fetch_redacts_credentials_in_errors(monkeypatch):
    from app.integrations.prod import directory_discovery as dd

    async def boom(url):
        return None

    class BoomClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            raise RuntimeError("connect failed via http://user:s3cret@proxy.example:8000")

    monkeypatch.setattr("app.integrations.prod.net_safety.assert_public_url", boom)

    async def boom_fetch(*_a, **_k):
        raise ImportError("skip impersonation")

    monkeypatch.setattr("app.integrations.prod.browser_fetch._curl_cffi_fetch", boom_fetch)
    monkeypatch.setattr("app.integrations.prod.browser_fetch._scrapling_fetch", boom_fetch)
    monkeypatch.setattr("httpx.AsyncClient", BoomClient)
    result = asyncio.run(dd._proxy_fetch("https://www.yellowpages.com/x", "http://user:s3cret@proxy.example:8000"))
    assert result["ok"] is False
    assert "s3cret" not in (result.get("error") or "")
    assert "***:***@" in (result.get("error") or "")


def test_ci_and_local_validation_skip_proxy_autostart(monkeypatch):
    from app.integrations.prod import proxy_autostart as pa

    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.delenv("LEADX_PROXY_AUTOSTART", raising=False)
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("LOCAL_VALIDATION_MODE", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(pa.sys, "modules", {k: v for k, v in pa.sys.modules.items() if k != "pytest"})
    assert pa._autostart_disabled() is True
    monkeypatch.setenv("PROXY_POOL_URL", "http://127.0.0.1:8099/proxies")
    assert pa._autostart_disabled() is False
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    monkeypatch.setenv("LOCAL_VALIDATION_MODE", "true")
    assert pa._autostart_disabled() is True


def test_session_template_rotates_each_request(monkeypatch):
    monkeypatch.setenv("RESIDENTIAL_PROXY_URL", "http://user-session-{session}:s3cret@gate.example:7000")
    monkeypatch.delenv("LEADX_DIRECTORY_PROXY", raising=False)
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    first = pp.next_proxy("https://www.yellowpages.com/a")
    second = pp.next_proxy("https://www.yellowpages.com/b")
    assert first and second and first != second
    assert first.startswith("http://user-session-") and ":s3cret@gate.example:7000" in first
    assert "s3cret" not in pp.redact_proxy(first)
    assert "{session}" not in first


def test_residential_gateway_beats_free_pool(monkeypatch, tmp_path):
    path = tmp_path / "clean.txt"
    path.write_text("http://1.1.1.1:8080\n")
    monkeypatch.setenv("PROXY_POOL_FILE", str(path))
    monkeypatch.setenv("PROXY_POOL_URL", "http://pool.test/proxies")
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("RESIDENTIAL_PROXY_URL", "http://user:s3cret@resi.example:8000")
    got = pp.next_proxy("https://www.yellowpages.com/x")
    assert got == "http://user:s3cret@resi.example:8000"
    monkeypatch.delenv("RESIDENTIAL_PROXY_URL", raising=False)
    monkeypatch.setenv("LEADX_DIRECTORY_PROXY", "http://dir:pw@dir.example:8000")
    assert pp.next_proxy("https://www.yellowpages.com/x") == "http://dir:pw@dir.example:8000"
    monkeypatch.delenv("LEADX_DIRECTORY_PROXY", raising=False)
    assert pp.next_proxy("https://www.yellowpages.com/x") == "http://1.1.1.1:8080"


def test_isp_proxy_list_parsing_and_tier_priority(monkeypatch, tmp_path):
    assert pp.parse_proxy_line("10.0.0.8:8000") == "http://10.0.0.8:8000"
    parsed = pp.parse_proxy_line("10.0.0.9:8000:user:p@ss")
    assert parsed.startswith("http://user:") and parsed.endswith("@10.0.0.9:8000")
    assert "p@ss" not in pp.redact_proxy(parsed) and "user" not in pp.redact_proxy(parsed)
    assert pp.parse_proxy_line("socks5://alice:pw@4.4.4.4:1080") in (None, "socks5://alice:pw@4.4.4.4:1080")
    webshare = pp.parse_isp_payload({
        "results": [{"proxy_address": "10.0.0.10", "port": 9000, "username": "wu", "password": "secretpw"}]
    })
    assert webshare and webshare[0].endswith("@10.0.0.10:9000")
    assert "secretpw" not in pp.redact_proxy(webshare[0])
    text = pp.parse_isp_payload("10.0.0.11:8000:u1:pw1\nhttp://u2:pw2@10.0.0.12:8000\n")
    assert len(text) == 2

    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    monkeypatch.setenv("ISP_PROXY_LIST_URL", "http://isp.test/list")
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)
    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    monkeypatch.delenv("LEADX_DIRECTORY_PROXY", raising=False)
    monkeypatch.setattr(pp, "_fetch_isp_list", lambda url, timeout=5.0: ["http://isp:secret@isp.example:8000"])
    monkeypatch.setenv("RESIDENTIAL_PROXY_URL", "http://user:s3cret@resi.example:8000")
    assert pp.next_proxy("https://www.yellowpages.com/x") == "http://user:s3cret@resi.example:8000"
    monkeypatch.delenv("RESIDENTIAL_PROXY_URL", raising=False)
    pp.reset_state()
    got = pp.next_proxy("https://www.yellowpages.com/x")
    assert got == "http://isp:secret@isp.example:8000"
    assert "secret" not in pp.redact_proxy(got)


def test_cloudflare_block_detection_and_domain_cooldown(monkeypatch):
    assert pp.is_waf_block(403, {"cf-mitigated": "challenge"}, "", "") is True
    assert pp.is_waf_block(503, {"server": "cloudflare"}, "Just a moment...", "") is True
    assert pp.is_waf_block(200, {}, "Attention Required! | Cloudflare", "") is True
    assert pp.is_waf_block(None, {}, "", "SSL certificate verify failed") is True
    assert pp.is_waf_block(200, {}, "<html>dentists</html>", "") is False
    monkeypatch.setenv("PROXY_POOL_COOLDOWN", "60")
    pp.mark_domain_cooldown("https://www.yellowpages.com/x", "cf-mitigated")
    assert pp.domain_cooling("yellowpages.com") is True
    monkeypatch.setenv("LEADX_DIRECTORY_PROXY", "http://user:s3cret@dir.example:8000")
    assert pp.next_proxy("https://www.yellowpages.com/x") is None


def test_large_200_yellowpages_html_with_challenge_platform_is_not_waf():
    html = (
        "<html><head><title>Best 30 Dentists in Austin, TX</title></head><body>"
        + ("<div class='listing'>Austin Dental</div>" * 800)
        + "<script src='/cdn-cgi/challenge-platform/h/g/scripts/dummy.js'></script>"
        + ("x" * 50000)
        + "</body></html>"
    )
    assert len(html) > 20000
    assert "challenge-platform" in html
    assert pp.is_waf_block(200, {"server": "cloudflare"}, html, "") is False


def test_genuine_cloudflare_interstitial_is_waf():
    assert pp.is_waf_block(200, {"cf-mitigated": "challenge"}, "<html>ok</html>", "") is True
    assert pp.is_waf_block(200, {}, "<html><title>Just a moment...</title><body>challenge</body></html>", "") is True
    assert pp.is_waf_block(403, {}, "<html><title>Attention Required! | Cloudflare</title></html>", "") is True
    assert pp.is_waf_block(200, {}, "<html><title>Attention Required! | Cloudflare</title></html>", "") is True


def test_session_gateway_still_rotates_after_domain_waf(monkeypatch):
    monkeypatch.setenv("RESIDENTIAL_PROXY_URL", "http://user-session-{session}:s3cret@gate.example:7000")
    monkeypatch.delenv("LEADX_DIRECTORY_PROXY", raising=False)
    monkeypatch.setenv("PROXY_POOL_COOLDOWN", "60")
    first = pp.next_proxy("https://www.yellowpages.com/x")
    pp.mark_unhealthy(first, "http_403")
    pp.mark_domain_cooldown("https://www.yellowpages.com/x", "waf")
    second = pp.next_proxy("https://www.yellowpages.com/x")
    third = pp.next_proxy("https://www.yellowpages.com/x")
    assert first and second and third
    assert len({first, second, third}) == 3
    assert all(p.startswith("http://user-session-") and p.endswith("@gate.example:7000") for p in (first, second, third))
    assert "s3cret" not in pp.redact_proxy(second)


def test_safe_get_signature_still_direct_when_unconfigured(monkeypatch):
    from app.integrations.prod import net_safety as ns

    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)

    async def blocked(url):
        return "loopback"

    monkeypatch.setattr(ns, "assert_public_url", blocked)
    response, error = asyncio.run(ns.safe_get("http://127.0.0.1/"))
    assert response is None and error == "blocked:loopback"
