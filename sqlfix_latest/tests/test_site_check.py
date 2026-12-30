"""The free website check reads one public home page and names the gaps; it never claims anything about a page it could not read."""
import asyncio
from types import SimpleNamespace

from app.api.prod import public_count_api as api
from app.integrations.prod import enricher


def _run(monkeypatch, html, allowed=True):
    async def free(*a, **k): return None

    async def may(url): return allowed

    async def fetch(url, *a, **k): return {"ok": bool(html), "html": html}
    monkeypatch.setattr(api, "check_rate_limit_async", free)
    monkeypatch.setattr(api, "client_ip", lambda r: "1.2.3.4")
    monkeypatch.setattr(enricher, "home_allowed", may)
    monkeypatch.setattr(enricher, "fetch_scrapling", fetch)
    return asyncio.run(api.site_check(SimpleNamespace(), url="example.com"))


def test_names_the_gaps_of_a_read_page(monkeypatch):
    out = _run(monkeypatch, "<html><head></head><body>" + "Hair and nails. " * 60 + "</body></html>")
    assert out["checked"] and "Not built for phones" in out["found"] and "No online booking found on the home page" in out["found"]


def test_no_claim_about_a_page_not_read(monkeypatch):
    assert _run(monkeypatch, "") == {"checked": False, "url": "https://example.com"}
    assert _run(monkeypatch, "<html><head></head>" + "x" * 900, allowed=False)["checked"] is False
