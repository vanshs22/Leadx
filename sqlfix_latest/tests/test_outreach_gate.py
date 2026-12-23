"""Every send path shares one outreach safety gate: verified email and EU/UK exclusion, over the evidence the pipeline really stores."""
import pytest

from app.integrations.prod.contact_state import email_level
from app.integrations.prod.email_outreach import outreach_block_reason


def lead(**kw):
    base = {"email": "owner@acmeroofing.com", "website": "https://www.acmeroofing.com", "email_status": "unknown", "email_valid": True, "country_code": "US"}
    base.update(kw)
    return base


def test_own_domain_mx_confirmed_email_is_allowed_even_though_email_status_is_unknown():
    # real data: leads_global.email_status is 'unknown' for every row; enrichment.email_valid carries the evidence
    assert email_level(lead()) == "probable"
    assert outreach_block_reason(lead()) is None


@pytest.mark.parametrize("email", ["dana@gmail.com", "owner@someagency.com", "info@acmeroofing.net.evil.com"])
def test_free_mail_and_other_domains_are_blocked_without_a_verifier(email):
    assert outreach_block_reason(lead(email=email)) == "email_not_verified"


def test_provider_verified_free_mail_is_allowed():
    assert outreach_block_reason(lead(email="dana@gmail.com", email_status="valid")) is None


def test_invalid_and_disposable_are_blocked():
    assert outreach_block_reason(lead(email_valid=False)) == "email_not_verified"
    assert outreach_block_reason(lead(email="x@mailinator.com", website="https://mailinator.com")) == "email_not_verified"


def test_eu_uk_excluded_by_default_and_configurable():
    assert outreach_block_reason(lead(country_code="DE")) == "eu_uk_excluded"
    assert outreach_block_reason(lead(country_code="GB")) == "eu_uk_excluded"
    assert outreach_block_reason(lead(country_code="DE"), exclude_eu_uk=False) is None


def test_campaign_can_relax_verification_explicitly():
    assert outreach_block_reason(lead(email="dana@gmail.com"), require_verified_email=False) is None


def test_contact_readiness_matches_the_send_gate():
    from app.integrations.prod.contact_state import contact_readiness
    own = lead(phone_e164="+16155550142")
    assert contact_readiness(own)["channel"] == "email_ready" and outreach_block_reason(own) is None
    personal = lead(email="dana@gmail.com", phone_e164="+16155550142")
    assert contact_readiness(personal)["channel"] == "call_ready" and outreach_block_reason(personal) == "email_not_verified"
    nothing = {"name": "X", "email": None}
    assert contact_readiness(nothing)["channel"] == "needs_contact"
    assert "personal or third-party" in contact_readiness(personal)["reason"]
