from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.integrations.prod import send_policy, sequences


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture
def db(fake_supabase, monkeypatch):
    monkeypatch.setattr(send_policy, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(sequences, "get_supabase", lambda: fake_supabase)
    monkeypatch.setattr("app.integrations.prod.notifications.notify_sync", lambda **k: None)
    send_policy._health_cache.clear()
    fake_supabase.store.update({"email_sends": [{"id": f"s{i}", "tenant_id": "t1", "status": "sent", "created_at": _now()} for i in range(100)],
                                "email_bounces": [], "email_replies": []})
    return fake_supabase


def _bounces(db, n, kind="Bounce", btype="Permanent"):
    db.store["email_bounces"] += [{"tenant_id": "t1", "event_type": kind, "bounce_type": btype, "created_at": _now()} for _ in range(n)]


def test_healthy_workspace_sends_and_high_bounce_rate_pauses(db):
    _bounces(db, 1)
    assert send_policy.deliverability_health("t1")["ok"] is True          # 1% hard bounces: under the 2% line
    send_policy._health_cache.clear()
    _bounces(db, 1)
    h = send_policy.deliverability_health("t1")
    assert h["ok"] is False and h["reason"] == "paused_high_bounce_rate" and h["hard_bounce_pct"] == 2.0


def test_complaints_pause_and_small_samples_never_pause(db):
    _bounces(db, 1, kind="Complaint", btype=None)
    send_policy._health_cache.clear()
    assert send_policy.deliverability_health("t1")["reason"] == "paused_high_complaint_rate"   # 1 in 100 = 1%
    db.store["email_sends"] = db.store["email_sends"][:10]
    send_policy._health_cache.clear()
    assert send_policy.deliverability_health("t1")["ok"] is True  # 10 sends is too few to judge


def test_rising_complaints_warn_once_before_the_pause(db, monkeypatch):
    sent = []
    monkeypatch.setattr("app.integrations.prod.notifications.notify_sync", lambda **k: sent.append(k["kind"]))
    db.store["email_sends"] = [{"id": f"s{i}", "tenant_id": "t1", "status": "sent", "created_at": _now()} for i in range(800)]
    _bounces(db, 1, kind="Complaint", btype=None)  # 0.125%
    h = send_policy.deliverability_health("t1")
    assert (h["ok"], h["warning"]) == (True, "complaints_rising") and sent == ["sending_warning"]


@pytest.mark.asyncio
async def test_any_human_reply_stops_a_sequence_but_out_of_office_does_not(db):
    db.store["email_replies"] = [{"tenant_id": "t1", "assignment_id": "a1", "category": "auto_reply"}]
    assert await sequences._reply_requires_stop("t1", "a1") is False
    db.store["email_replies"].append({"tenant_id": "t1", "assignment_id": "a1", "category": "question"})
    assert await sequences._reply_requires_stop("t1", "a1") is True
    assert await sequences._reply_requires_stop("t1", "a1", stop_on_reply=False) is False
    db.store["email_replies"].append({"tenant_id": "t1", "assignment_id": "a1", "category": "opt_out"})
    assert await sequences._reply_requires_stop("t1", "a1", stop_on_reply=False) is True


def test_sender_auth_flags_missing_and_duplicate_records():
    from app.integrations.prod.sender_auth import evaluate
    good = evaluate("acme.com", ["v=spf1 include:amazonses.com ~all", "google-site-verification=x"], ["v=DMARC1; p=quarantine; rua=mailto:d@acme.com"])
    assert good["ok"] and good["dmarc_policy"] == "quarantine"
    bad = evaluate("acme.com", ["v=spf1 a ~all", "v=spf1 mx ~all"], [])
    assert not bad["ok"] and len(bad["problems"]) == 2 and bad["spf"] is None
    assert evaluate("acme.com", None, None)["problems"][0].startswith("DNS did not answer")


def test_out_of_office_return_date_is_read_and_bounded():
    from datetime import date
    from app.integrations.prod.inbound_classify import ooo_return_date
    today = date(2026, 11, 30)
    assert ooo_return_date("I'm out of the office and will be back on December 8th.", today) == date(2026, 12, 8)
    assert ooo_return_date("Away until 3 Jan, limited access to email.", today) == date(2027, 1, 3)
    assert ooo_return_date("I return 12/10. For urgent matters call the office.", today) == date(2026, 12, 10)
    assert ooo_return_date("Thanks for your email, I will reply soon.", today) is None
    assert ooo_return_date("Back on June 20.", today) is None  # more than 60 days out: probably not a return date
