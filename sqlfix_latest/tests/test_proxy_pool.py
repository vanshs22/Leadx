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
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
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


def test_safe_get_signature_still_direct_when_unconfigured(monkeypatch):
    from app.integrations.prod import net_safety as ns

    monkeypatch.delenv("PROXY_POOL_URL", raising=False)
    monkeypatch.delenv("PROXY_POOL_FILE", raising=False)

    async def blocked(url):
        return "loopback"

    monkeypatch.setattr(ns, "assert_public_url", blocked)
    response, error = asyncio.run(ns.safe_get("http://127.0.0.1/"))
    assert response is None and error == "blocked:loopback"
