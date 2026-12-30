"""A week-old website need is looked at again before it is sold; dated events and fresh sightings are not."""
import asyncio
from datetime import datetime, timedelta, timezone

from app.integrations.prod import offers, qa


def test_only_an_old_site_need_is_read_again(fake_supabase, monkeypatch):
    monkeypatch.setattr(offers, "_sb", lambda: fake_supabase)
    asked = []

    async def gone(tenant_id, lead_id, kinds):
        asked.append(lead_id)
        return True
    monkeypatch.setattr(qa, "need_is_wrong", gone)
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).isoformat()
    fake_supabase.store["lead_signals"] = [
        {"lead_id": "old", "signal_type": "no_website", "observed_at": old},
        {"lead_id": "fresh", "signal_type": "no_website", "observed_at": now.isoformat()},
        {"lead_id": "event", "signal_type": "new_business", "observed_at": old},
    ]
    needs = ("no_website", "new_business")
    assert [asyncio.run(offers.still_true("t", lead, needs)) for lead in ("old", "fresh", "event")] == [False, True, True]
    assert asked == ["old"]
