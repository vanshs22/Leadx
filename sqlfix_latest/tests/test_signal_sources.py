"""Tools, permit and news signals carry a source and a date; namesakes and other addresses are not attached."""
from datetime import datetime, timezone

import httpx
import pytest

from app.integrations.prod import buying_signals as b


def test_tools_are_read_from_the_companys_pages():
    found = b.hiring_from_html('<script src="https://assets.calendly.com/w.js"></script><link href="/wp-content/x.css">')
    assert found["tools"] == ["Calendly", "WordPress"] and found["seen_at"]


@pytest.mark.asyncio
async def test_permit_and_news_signals(monkeypatch):
    now = datetime.now(timezone.utc)
    b._cache.clear()
    monkeypatch.setattr(b, "_NEWS_GAP", 0)

    def handler(request):
        if "cityofchicago" in request.url.host:
            assert "street_number='809'" in request.url.params["$where"] and "RANDOLPH" in request.url.params["$where"]
            return httpx.Response(200, json=[{"issue_date": now.strftime("%Y-%m-%dT00:00:00.000")}])
        return httpx.Response(200, json={"articles": [{"title": "Another Goat opens", "seendate": "x"},
                                                      {"title": "Girl & The Goat expands", "seendate": now.strftime("%Y%m%dT000000Z"), "url": "https://n.test/a"}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        permit = await b._permit(c, "809 W Randolph St", "Chicago")
        news = await b._news(c, "Girl & the Goat", "Chicago")
        assert await b._news(c, "Goat", "Chicago") is None and await b._permit(c, "809 W Randolph St", "Austin") is None
    signals = {s["signal_type"]: s for s in b.build_signals([permit, news])}
    assert signals["permit_or_expansion"]["source"] == "city_permit_record" and signals["permit_or_expansion"]["evidence"]["source_url"]
    assert "Girl & The Goat expands" in signals["news_mention"]["text"]
