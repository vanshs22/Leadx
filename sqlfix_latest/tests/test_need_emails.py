"""The human-written emails: short, clean, true to what was seen, and used by the autopilot before any model."""
import pytest

from app.integrations.prod import need_emails
from app.integrations.prod.email_composer import ai_tells, check_body, check_subject
from app.integrations.prod.offers import OFFERS

SEEN = {"detail": "slow load", "missing": "title and description", "tools": "Jane, Stripe"}


def test_every_need_a_seller_can_pick_has_an_email_and_each_is_short_and_clean():
    wanted = {n for _, needs in OFFERS.values() for n in needs}
    assert wanted <= set(need_emails.EMAILS)
    for need in need_emails.EMAILS:
        for step in (1, 2, 3):
            mail = need_emails.render({"signal_type": need, "evidence": SEEN}, step, company="Oak Family Dental Care", owner="Pat Lee",
                                      offer="websites and online booking for local dentists.", sender="Sam Roe")
            assert len(mail["body_text"].split()) < 90, (need, step)
            assert not ai_tells(mail["subject"] + "\n" + mail["body_text"]), (need, step)
            assert check_body(mail["body_html"])["verdict"] != "poor" and check_subject(mail["subject"])["verdict"] != "poor", (need, step)
            assert mail["body_text"].startswith("Hi Pat,") and mail["body_text"].endswith("Sam Roe")


def test_scraped_words_cannot_add_markup_or_lines_and_a_missing_fact_means_no_email():
    mail = need_emails.render({"signal_type": "no_website"}, 1, company="<b>Oak</b>\r\nBcc: x@y.z", owner="", offer="", sender="Sam")
    assert "<b>" not in mail["body_html"] and "\n" not in mail["subject"] and mail["body_text"].startswith("Hi there,")
    assert need_emails.render({"signal_type": "tools_in_use", "evidence": {}}, 1, company="Oak", owner="", offer="", sender="") is None
    assert need_emails.render({"signal_type": "no_website"}, 4, company="Oak", owner="", offer="", sender="") is None


def test_ai_wording_is_caught_and_plain_wording_is_not():
    assert ai_tells("We leverage a seamless tool \u2014 it's not a cost, it is growth for [your business]")
    assert not ai_tells("I could not find a way to book online. Worth a call?")


@pytest.mark.asyncio
async def test_the_autopilot_writes_from_the_proven_need_and_never_asks_a_model_for_it(fake_supabase, monkeypatch):
    from app.integrations.prod import autonomous_copy, llm_copy

    fake_supabase.store.update({
        "autonomous_campaigns": [{"id": "c1", "tenant_id": "t1", "icp_id": "i1", "offer": "online booking", "auto_send": True}],
        "icp_profiles": [{"id": "i1", "offer_category": "booking"}],
        "lead_assignments": [{"id": "a1", "lead_id": "l1"}], "leads_global": [{"id": "l1", "name": "Oak Dental"}], "campaign_email_copies": [],
        "lead_signals": [{"lead_id": "l1", "signal_type": "no_online_booking", "strength": 0.6, "expires_at": "2999-01-01", "tenant_id": None}],
    })
    monkeypatch.setattr(autonomous_copy, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(autonomous_copy, "outreach_profile", lambda _t: {"sender_name": "Sam", "product_description": ""})

    async def no_model(_):
        raise AssertionError("the model must not be asked")
    monkeypatch.setattr(llm_copy, "write_personalized_email", no_model)

    row = await autonomous_copy.get_or_create_copy("c1", "e1", "a1", 1, "s", "<p>b</p>")
    assert row["provider"] == "library" and row["approved"] is True and "could not find a way to book online" in row["body_text"]


def test_a_seller_of_lead_lists_can_run_the_autopilot_and_every_screen_offers_the_same_choices(fake_supabase, monkeypatch):
    from pathlib import Path

    from app.integrations.prod import autonomous_campaigns as ac

    monkeypatch.setattr(ac, "get_supabase", lambda: fake_supabase)
    fake_supabase.store["icp_profiles"] = [{"id": "i1", "tenant_id": "t1", "vertical": "marketing agency", "offer_category": "leads"}]
    assert ac._audience("t1", "i1")["id"] == "i1"
    root = Path(__file__).parent.parent
    screen = (root / "lead-crm-portal/lib/offers.ts").read_text()
    order = (root / "app/api/prod/bulk_orders_api.py").read_text().split('pattern=r"^(websites|', 1)[1].split(")$", 1)[0]
    assert all(f'["{key}", "{label}' in screen for key, (label, _) in OFFERS.items())
    assert {"websites", *order.split("|")} == set(OFFERS) - {"other"}
