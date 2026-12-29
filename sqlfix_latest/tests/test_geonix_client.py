"""Geonix gateway for directory pages: no network, no real key."""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import unquote

import httpx
import pytest

from app.integrations.prod import directory_discovery as dd
from app.integrations.prod import geonix_client as gx

KEY = "test-key-1234567890"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("GEONIX_API_KEY", "GEONIX_LIST_ID", "GEONIX_COUNTRY", "GEONIX_GATEWAY_HOST", "GEONIX_GATEWAY_PORT",
                 "GEONIX_USERNAME_TEMPLATE", "LEADX_DIRECTORY_PROXY"):
        monkeypatch.delenv(name, raising=False)
    gx.reset_state()
    yield
    gx.reset_state()


def _lists(monkeypatch, traffic=(10 * 1024**3, 0)):
    calls: list[str] = []

    def get(path, params=None, accept="application/json"):
        calls.append(path)
        if path == "resident/lists":
            return {"status": "success", "data": {"items": [{"id": 7, "login": "acct", "password": "p@ss"}]}}
        return {"status": "success", "data": {"traffic_limit": traffic[0], "traffic_usage": traffic[1]}}

    monkeypatch.setattr(gx, "_http_get", get)
    return calls


def test_no_key_no_call_no_proxy(monkeypatch):
    calls = _lists(monkeypatch)
    assert gx.gateway_url() == "" and calls == []


def test_gateway_keeps_one_session_and_is_cached(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", KEY)
    calls = _lists(monkeypatch)
    first = gx.gateway_url()
    assert unquote(first) == f"http://acct_c_US_s_{gx._SESSION}:p@ss@us.res.geonix.com:10000"
    assert gx.gateway_url() == first and calls.count("resident/lists") == 1


def test_username_host_and_port_follow_the_dashboard(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", KEY)
    monkeypatch.setenv("GEONIX_USERNAME_TEMPLATE", "{login}-country-{country}")
    monkeypatch.setenv("GEONIX_GATEWAY_HOST", "gw.example")
    monkeypatch.setenv("GEONIX_GATEWAY_PORT", "9000")
    _lists(monkeypatch)
    assert gx.gateway_url() == "http://acct-country-US:p%40ss@gw.example:9000"


def test_a_failure_is_remembered_and_the_key_is_not_logged(monkeypatch, caplog):
    monkeypatch.setenv("GEONIX_API_KEY", KEY)
    calls = []

    def boom(path, params=None, accept="application/json"):
        calls.append(path)
        raise gx.GeonixError(f"401 for https://geonix.com/personal/api/v1/{KEY}/resident/lists")

    monkeypatch.setattr(gx, "_http_get", boom)
    with caplog.at_level(logging.INFO):
        assert [gx.gateway_url(), gx.gateway_url(), gx.gateway_url()] == ["", "", ""]
    assert len(calls) == 1 and KEY not in caplog.text


def test_httpx_request_log_hides_the_key(monkeypatch, caplog):
    monkeypatch.setenv("GEONIX_API_KEY", KEY)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    with caplog.at_level(logging.INFO, logger="httpx"), httpx.Client(transport=transport) as client:
        client.get(f"https://geonix.com/personal/api/v1/{KEY}/resident/package")
    assert "resident/package" in caplog.text and KEY not in caplog.text


def test_low_traffic_warns(monkeypatch, caplog):
    monkeypatch.setenv("GEONIX_API_KEY", KEY)
    _lists(monkeypatch, traffic=(3 * 1024**3, 3 * 1024**3 - 1000))
    with caplog.at_level(logging.WARNING):
        assert gx.gateway_url()
    assert "traffic is low" in caplog.text


def _through_proxy(monkeypatch, handler):
    seen: list[str] = []

    def record(request):
        seen.append(str(request.url))
        return handler(request)

    real = httpx.AsyncClient

    def client(**kwargs):
        kwargs.pop("proxy")
        return real(transport=httpx.MockTransport(record), **kwargs)

    async def public(_url):
        return None

    async def allowed(_url, _domain):
        return True

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr("app.integrations.prod.net_safety.assert_public_url", public)
    monkeypatch.setattr(dd, "_robots_ok", allowed)
    result = asyncio.run(dd._proxy_fetch("https://www.yellowpages.com/austin-tx/dentists", "http://u:p@gw.example:1"))
    return result, seen


def test_a_redirect_is_followed_to_the_real_page(monkeypatch):
    def handler(request):
        if request.url.path == "/austin-tx/dentists":
            return httpx.Response(301, headers={"location": "/austin-tx/dentists-2"}, text="moved")
        return httpx.Response(200, text="the listings")

    result, seen = _through_proxy(monkeypatch, handler)
    assert result["ok"] and result["html"] == "the listings" and len(seen) == 2


def test_a_redirect_to_another_site_is_a_failure_not_a_page(monkeypatch):
    result, seen = _through_proxy(monkeypatch, lambda r: httpx.Response(302, headers={"location": "https://elsewhere.example/"}, text="moved"))
    assert not result["ok"] and not result.get("html") and len(seen) == 1


def test_a_refused_page_is_asked_once(monkeypatch):
    result, seen = _through_proxy(monkeypatch, lambda r: httpx.Response(403, text="no"))
    assert result == {"ok": False, "html": "", "status": 403} and len(seen) == 1


def test_directory_fetch_uses_the_geonix_address(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", KEY)
    _lists(monkeypatch)
    used: list[str] = []

    async def fake(url, proxy):
        used.append(proxy)
        return {"ok": True, "html": "<html>ok</html>", "status": 200}

    async def allowed(_url, _domain):
        return True

    monkeypatch.setattr(dd, "_proxy_fetch", fake)
    monkeypatch.setattr(dd, "_robots_ok", allowed)
    monkeypatch.setenv("LEADX_DIRECTORY_MIN_INTERVAL", "0")
    assert asyncio.run(dd.fetch_page("https://www.superpages.com/austin-tx/dentists")) == "<html>ok</html>"
    assert used and "us.res.geonix.com:10000" in used[0]
