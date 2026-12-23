"""A page reader that cannot run is reported, not discovered later as missing lead data."""
import pytest

from app.integrations.prod import reader_check


@pytest.mark.asyncio
async def test_working_missing_and_blind_readers_are_told_apart():
    async def missing(url):
        import a_reader_that_is_not_installed  # noqa: F401
    async def blind(url):
        return "<html></html>"
    out = await reader_check.check_readers({"direct": reader_check._READERS["direct"], "crawl4ai": (missing, "x"), "browser": (blind, "x")})
    assert out["direct"]["ok"] is True
    assert out["crawl4ai"]["error"] == "not installed: a_reader_that_is_not_installed"
    assert out["browser"]["error"] == "page came back without its text"


@pytest.mark.asyncio
async def test_a_broken_reader_is_stored_and_alerts_admins(monkeypatch):
    seen, alerts = [], []
    async def fake_check():
        return {"direct": {"ok": True, "ms": 5, "error": None}, "browser": {"ok": False, "ms": 9, "error": "no Chromium"}}
    async def fake_notify(**k):
        alerts.append(k)
    monkeypatch.setattr(reader_check, "check_readers", fake_check)
    monkeypatch.setattr("app.integrations.prod.platform_control.provider_observation", lambda p, op, **k: seen.append((p, k["ok"], k["error"])))
    monkeypatch.setattr("app.integrations.prod.notifications.notify", fake_notify)
    await reader_check.check_and_report()
    assert seen == [("reader:direct", True, None), ("reader:browser", False, "no Chromium")]
    assert len(alerts) == 1 and alerts[0]["scope"] == "admin" and "browser" in alerts[0]["title"]
