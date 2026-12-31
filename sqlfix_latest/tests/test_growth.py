import asyncio

import pytest
from fastapi import HTTPException

from app.api.prod import growth_tools_api as growth

TENANT = "11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize("words,expected", [
    ("find 200 roofers in Texas without online booking, write, book calls", ("", "TX", 200, "booking")),
    ("50 dentists in Austin TX with no website", ("Austin", "TX", 50, "websites")),
    ("plumbers in Ohio", ("", "OH", 100, "")),
])
def test_one_sentence_becomes_an_order_and_an_offer(words, expected):
    plan = growth.plan_from_words(words)
    assert (plan["city"], plan["region"], plan["count"], plan["offer_category"]) == expected, plan
    assert plan["vertical"]


def test_what_the_customer_typed_is_escaped_in_the_emails():
    first, second = growth.emails({"opening": "Hi."}, "<script>x</script>", "")
    assert "<script>" not in first["body_html"] and "{{booking_link}}" not in second["body_html"]
    assert "{{booking_link}}" in growth.emails({"opening": "Hi."}, "x", "https://a.example/book/1")[0]["body_html"]


def test_a_changed_form_link_is_refused(monkeypatch, fake_supabase):
    monkeypatch.setattr(growth, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(growth, "link_token", lambda tenant, what, version: "a" * 32 if tenant == TENANT else "b" * 32)
    token = growth.form_token(TENANT)
    for bad in (token[:-1] + "0", "nonsense", "2" * 32 + "-" + "a" * 32):
        with pytest.raises(HTTPException) as refused:
            asyncio.run(growth._form_tenant(bad))
        assert refused.value.status_code == 404


def test_referral_reward_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("LEADX_REFERRAL_LEADS", "0")
    assert growth.reward_referrals() == 0
