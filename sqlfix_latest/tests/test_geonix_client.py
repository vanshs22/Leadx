"""Geonix API helper: gateway build, download fallback, redaction, read-only package info."""
from app.integrations.prod import geonix_client as gx
from app.integrations.prod import proxy_pool as pp


LISTS = {
    "status": "success",
    "data": {
        "items": [
            {
                "id": 3350393,
                "title": "US Washington",
                "login": "USER",
                "password": "PASS",
                "rotation": 0,
            }
        ]
    },
    "errors": [],
}


def setup_function():
    gx.reset_state()
    pp.reset_state()


def teardown_function():
    gx.reset_state()
    pp.reset_state()


def test_live_geonix_calls_stay_off_in_pytest(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "live-secret-key")
    monkeypatch.delenv("GEONIX_API_IN_TESTS", raising=False)
    assert gx.live_calls_allowed() is False
    try:
        gx._http_get("resident/lists")
        raise AssertionError("live Geonix HTTP should stay off in pytest")
    except gx.GeonixError as exc:
        assert "disabled" in str(exc)
        assert "live-secret-key" not in str(exc)


def test_order_paths_are_rejected(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "live-secret-key")
    monkeypatch.setenv("GEONIX_API_IN_TESTS", "1")
    try:
        gx._http_get("order/make")
        raise AssertionError("order endpoints must stay blocked")
    except gx.GeonixError as exc:
        assert "not allowed" in str(exc)


def test_api_key_builds_rotating_us_gateway(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "live-secret-key")
    monkeypatch.setenv("GEONIX_COUNTRY", "US")
    monkeypatch.delenv("GEONIX_GATEWAY_HOST", raising=False)
    monkeypatch.delenv("GEONIX_LIST_ID", raising=False)
    monkeypatch.delenv("RESIDENTIAL_PROXY_URL", raising=False)
    monkeypatch.delenv("LEADX_RESIDENTIAL_PROXY_URL", raising=False)
    calls = []

    def fake_get(path, params=None, accept="application/json"):
        calls.append(path)
        assert path == "resident/lists"
        return LISTS

    monkeypatch.setattr(gx, "_http_get", fake_get)
    template = gx.gateway_template()
    assert template == "http://USER_c_US_s_{session}:PASS@us.res.geonix.com:10000"
    monkeypatch.setenv("LEADX_PROXY_ROTATION_IN_TESTS", "1")
    first = pp.next_proxy("https://www.yellowpages.com/a")
    second = pp.next_proxy("https://www.yellowpages.com/b")
    assert first and second and first != second
    assert first.startswith("http://USER_c_US_s_") and first.endswith(":PASS@us.res.geonix.com:10000")
    assert "{session}" not in first
    assert "PASS" not in pp.redact_proxy(first)
    assert calls == ["resident/lists"]


def test_manual_residential_url_overrides_geonix(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "live-secret-key")
    monkeypatch.setenv("RESIDENTIAL_PROXY_URL", "http://manual:pw@gate.example:7000")
    monkeypatch.setattr(gx, "gateway_template", lambda force=False: "http://should-not-use:x@us.res.geonix.com:10000")
    assert pp.residential_gateway() == "http://manual:pw@gate.example:7000"


def test_download_fallback_when_list_has_no_password(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "live-secret-key")
    monkeypatch.setenv("GEONIX_COUNTRY", "US")
    calls = []

    def fake_get(path, params=None, accept="application/json"):
        calls.append((path, params))
        if path == "resident/lists":
            return {"status": "success", "data": {"items": [{"id": 99, "title": "empty"}]}}
        if path == "proxy/download/resident":
            assert params == {"listId": "99"}
            return "IP 1.2.3.4:10000; LOGIN: USER | PASSWORD: PASS;"
        raise AssertionError(path)

    monkeypatch.setattr(gx, "_http_get", fake_get)
    template = gx.gateway_template()
    assert template == "http://USER_c_US_s_{session}:PASS@us.res.geonix.com:10000"
    assert [c[0] for c in calls] == ["resident/lists", "proxy/download/resident"]


def test_api_key_is_masked_in_errors_and_redact_text(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "live-secret-key")
    leaked = "HTTPStatusError: 401 for url https://geonix.com/personal/api/v1/live-secret-key/resident/lists"
    assert "live-secret-key" not in gx.redact_text(leaked)
    assert "***" in gx.redact_text(leaked)
    assert "live-secret-key" not in pp.redact_text(leaked)
    proxy_err = "connect failed via http://USER_c_US_s_abc:PASS@us.res.geonix.com:10000"
    assert "PASS" not in pp.redact_text(proxy_err)
    assert "***:***@" in pp.redact_text(proxy_err)


def test_package_info_reports_remaining_traffic(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "live-secret-key")

    def fake_get(path, params=None, accept="application/json"):
        assert path == "resident/package"
        return {
            "status": "success",
            "data": {
                "is_active": True,
                "traffic_limit": 3 * 1024 * 1024 * 1024,
                "traffic_usage": 10,
                "expired_at": "01.01.2027 00:00:00",
                "auto_renew": False,
            },
        }

    monkeypatch.setattr(gx, "_http_get", fake_get)
    info = gx.package_info()
    assert info["ok"] is True and info["is_active"] is True
    assert info["traffic_remaining"] == 3 * 1024 * 1024 * 1024 - 10
    assert info["low_bandwidth"] is False
    assert "live-secret-key" not in str(info)


def test_http_error_from_live_client_is_redacted(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "live-secret-key")
    monkeypatch.setenv("GEONIX_API_IN_TESTS", "1")

    class BoomClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, headers=None):
            raise RuntimeError(f"failed GET {url}")

    monkeypatch.setattr("httpx.Client", BoomClient)
    try:
        gx._http_get("resident/package")
        raise AssertionError("expected GeonixError")
    except gx.GeonixError as exc:
        assert "live-secret-key" not in str(exc)
        assert "***" in str(exc)
