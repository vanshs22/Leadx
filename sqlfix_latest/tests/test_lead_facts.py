"""The lead page shows every fact with its source, and never claims a mailbox check that did not happen."""
from app.integrations.prod.lead_facts import build_facts

RAW = {"field_evidence": {"emails": [{"value": "office@acme.com", "role": True, "page": "https://acme.com/contact"}, {"value": "dana@acme.com", "person": "Dana Cole", "page": "https://acme.com/dana"}]},
       "email_contacts": [{"value": "office@acme.com", "source": "website", "status": "verified", "observed_at": "2026-12-23"}, {"value": "listing@acme.com", "source": "hints"},
                          {"value": "stranger@other.com", "source": "serper", "identity": False}],
       "people": [{"name": "Dana Cole", "title": "Owner", "email": "dana@acme.com", "page": "https://acme.com/dana"}],
       "gaps": {"phone": "not_on_site", "hours": "page_failed"}, "crawl": {"pages_crawled": 4, "failed": ["x"], "skipped": 2}}
LEAD = {"email": "office@acme.com", "email_valid": True, "phone_e164": "+15125550100"}


def test_an_address_on_the_website_is_not_called_confirmed():
    labels = {e["value"]: e["label"] for e in build_facts(LEAD, {"raw_extraction": RAW})["emails"]}
    assert labels == {"office@acme.com": "found_on_website", "dana@acme.com": "found_on_website", "listing@acme.com": "public_listing"}


def test_only_the_checked_address_is_confirmed():
    seen = [{"contact_value": "Office@acme.com", "status": "valid"}, {"contact_value": "dana@acme.com", "status": "syntax_mx_valid"}]
    labels = {e["value"]: e["label"] for e in build_facts(LEAD, {"raw_extraction": RAW}, seen)["emails"]}
    assert labels["office@acme.com"] == "mailbox_confirmed" and labels["dana@acme.com"] == "found_on_website"


def test_people_pages_and_open_gaps_are_shown():
    f = build_facts(LEAD, {"raw_extraction": RAW})
    assert f["people"][0]["email"] == "dana@acme.com" and f["pages"] == {"read": 4, "failed": 1, "skipped": 2}
    assert f["gaps"] == [{"field": "hours", "reason": "page_failed"}]  # the phone came from a listing, so it is not missing


def test_a_lead_enriched_before_this_existed_still_opens():
    f = build_facts({"email": "a@acme.com"}, None)
    assert f["emails"][0]["label"] == "unknown" and f["people"] == [] and f["gaps"] == []


def test_disagreeing_owner_and_address_show_both_and_matches_stay_quiet():
    from app.integrations.prod.lead_facts import build_facts
    raw = {"owner_name": "Sarah Lee", "address_parsed": {"streetAddress": "40 Court Street", "addressLocality": "Boston", "postalCode": "02108"}}
    facts = build_facts({"owner_name": "John Roe", "address": "12 Elm St, Boston MA"}, {"raw_extraction": raw})
    assert [(c["field"], c["kept"], c["other"]) for c in facts["conflicts"]] == [
        ("owner_name", "John Roe", "Sarah Lee"), ("address", "12 Elm St, Boston MA", "40 Court Street, Boston, 02108")]
    same = build_facts({"owner_name": "Dr. Sarah M. Lee", "address": "40 Court St, Boston MA 02108"}, {"raw_extraction": raw})
    assert same["conflicts"] == []


def test_linkedin_details_are_shown():
    page = {"company_url": "https://www.linkedin.com/company/acme", "employees": "2-10"}
    assert build_facts({}, {"raw_extraction": {"linkedin": page}})["linkedin"] == page
