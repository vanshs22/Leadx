from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.integrations.prod import ses_events


def _msg(btype="Transient", email="a@x.com"):
    return {"bounce": {"bounceType": btype, "bounceSubType": "General", "bouncedRecipients": [{"emailAddress": email}]}}


@pytest.mark.asyncio
async def test_third_transient_bounce_suppresses_but_first_two_do_not(fake_supabase, monkeypatch):
    monkeypatch.setattr(ses_events, "get_supabase", lambda: fake_supabase)
    fake_supabase.store.update({"email_bounces": [], "email_sends": []})
    suppressed: list[str] = []

    async def fake_suppress(email, reason): suppressed.append(reason)
    monkeypatch.setattr(ses_events, "_suppress", fake_suppress)
    monkeypatch.setattr("app.integrations.prod.notifications.notify_sync", lambda **k: None)

    async def bounce(*a):
        out = await ses_events.handle_bounce(_msg(*a))
        for r in fake_supabase.rows("email_bounces"):  # the real table defaults created_at to now()
            r.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        return out

    for _ in range(2):
        assert (await bounce())["suppressed"] == 0
    assert (await bounce())["suppressed"] == 1
    assert suppressed == ["ses_repeated_soft_bounce"]
    # a different address is unaffected, and a permanent bounce still suppresses at once
    assert (await bounce("Transient", "b@x.com"))["suppressed"] == 0
    assert (await bounce("Permanent", "c@x.com"))["suppressed"] == 1
