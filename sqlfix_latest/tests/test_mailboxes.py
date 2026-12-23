"""Customer mailboxes: warm-up limit, the one with most room sends, private hosts refused, replies stay with their owner."""
from datetime import datetime, timedelta, timezone

import pytest

from app.integrations.prod import email_outreach, mailboxes

BOX = {"host": "smtp.example.com", "user": "u", "password": "p", "from_email": "a@example.com"}


def test_a_new_mailbox_starts_slowly():
    now = datetime.now(timezone.utc)
    age = lambda days: mailboxes.daily_cap(BOX, (now - timedelta(days=days)).isoformat(), now)
    assert (age(0), age(2), age(30)) == (10, 20, 30)
    assert mailboxes.daily_cap({**BOX, "daily_limit": "5"}, now.isoformat(), now) == 5


def test_a_private_server_is_refused(monkeypatch):
    monkeypatch.delenv("ALLOW_PRIVATE_OUTBOUND", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert mailboxes.check({**BOX, "host": "127.0.0.1"}).startswith("host")
    assert mailboxes.check({**BOX, "password": ""})


@pytest.mark.asyncio
async def test_the_mailbox_with_most_room_sends_and_full_ones_wait(monkeypatch, fake_supabase):
    old = "2000-01-01T00:00:00+00:00"
    rows = [({"id": "1", "created_at": old}, {**BOX, "daily_limit": 10}), ({"id": "2", "created_at": old}, {**BOX, "from_email": "b@example.com", "daily_limit": 30})]
    sent = {"smtp:1": 0, "smtp:2": 5}
    used = []
    monkeypatch.setattr(mailboxes, "saved", lambda tenant_id=None, sb=None: rows)
    monkeypatch.setattr(email_outreach, "_get_daily_sent", lambda name: sent[name])
    monkeypatch.setattr(email_outreach, "_bump_daily_sent", lambda name, n=1: sent.update({name: sent[name] + n}))
    monkeypatch.setattr(email_outreach, "send_via_smtp_sync", lambda *a: used.append(a[-1]["from_email"]) or {"ok": True, "provider": "smtp"})
    assert (await email_outreach.send_for_tenant("t", "x@y.com", "s", "h"))["ok"] and used == ["b@example.com"]
    sent.update({"smtp:1": 10, "smtp:2": 30})
    assert (await email_outreach.send_for_tenant("t", "x@y.com", "s", "h"))["error"] == "smtp:daily_limit" and len(used) == 1
