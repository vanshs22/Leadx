"""An own-domain, MX-confirmed email is real evidence when SMTP cannot be probed; it must count, and the tier must follow the score."""
from app.integrations.prod.scoring import score_lead_v3

MX_OBS = {"observations": [{"status": "syntax_mx_valid", "mx_found": True}]}


def lead(**kw):
    base = {"name": "Acme Roofing", "website": "https://acmeroofing.com", "phone": "+16155550142", "category": "roofer",
            "google_rating": 4.7, "review_count": 80, "services": ["roofing"], "owner_name": "Dana Cole", "social_links": {"facebook": "x"},
            "email": "dana@acmeroofing.com", "email_verification": MX_OBS}
    base.update(kw)
    return base


def test_own_domain_mx_email_scores_16_and_can_reach_tier_a():
    score, tier, _, parts = score_lead_v3(lead(), industry="roofer")
    assert parts["email"] == 16
    assert score >= 72 and tier == "A"


def test_free_mail_address_does_not_get_the_probable_bonus():
    _, _, _, parts = score_lead_v3(lead(email="dana.cole@gmail.com"), industry="roofer")
    assert parts["email"] == 10


def test_invalid_email_scores_zero():
    _, tier, _, parts = score_lead_v3(lead(email_valid=False), industry="roofer")
    assert parts["email"] == 0 and tier != "A"


def test_provider_verified_email_still_gets_full_points():
    _, _, _, parts = score_lead_v3(lead(email_status="valid"), industry="roofer")
    assert parts["email"] == 22


def test_closed_business_is_never_upgraded():
    score, tier, _, _ = score_lead_v3(lead(business_status="CLOSED"), industry="roofer")
    assert (score, tier) == (0, "C")
