"""A new sending domain starts slowly by itself and never goes past the workspace's own limit."""
from datetime import date, timedelta

from app.integrations.prod import send_policy


def test_new_domain_ramps_up_and_respects_the_set_limit(fake_supabase, monkeypatch):
    monkeypatch.setattr(send_policy, "_sb", lambda: fake_supabase)
    today = date(2027, 1, 20)
    fake_supabase.store.update({"domain_warmup": [], "tenant_email_settings": [], "email_domain_daily": []})
    assert send_policy.warmup_cap("t", "new.test", today) == 10
    fake_supabase.store["email_domain_daily"] = [{"tenant_id": "t", "domain": "new.test", "day": str(today - timedelta(days=4)), "sent_count": 10}]
    assert send_policy.warmup_cap("t", "new.test", today) == 18
    fake_supabase.store["email_domain_daily"][0]["day"] = str(today - timedelta(days=300))
    assert send_policy.warmup_cap("t", "new.test", today) == send_policy.DEFAULT_DOMAIN_DAILY_CAP
    fake_supabase.store["tenant_email_settings"] = [{"tenant_id": "t", "domain": "new.test", "daily_limit": 5}]
    assert send_policy.warmup_cap("t", "new.test", today) == 5
