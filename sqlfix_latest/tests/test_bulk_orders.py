import pytest

from app.api.prod.bulk_orders_api import _cell
from app.integrations.prod.bulk_orders import _has, to_lead


def raw(**kw):
    return {"id": "abc", "name": "Oak Dental", "phone": "+12125550199", "website": "https://www.oakdental.com/", "email": "info@oakdental.com",
            "socials": ["https://www.facebook.com/oakdental"], "street": "1 Main St", "city": "Austin", "region": "US-TX", "postcode": "78701",
            "category": "dentist", "confidence": 0.9} | kw


def test_a_business_becomes_a_clean_lead():
    lead = to_lead(raw(phone="+15124739500"), "dentist", "US")
    assert (lead["phone_e164"], lead["website_domain"], lead["email"], lead["state"]) == ("+15124739500", "oakdental.com", "info@oakdental.com", "TX")
    assert lead["tier"] in "ABC" and lead["raw_data"]["social_links"]["facebook"].endswith("/oakdental")


@pytest.mark.parametrize("change,field", [
    ({"email": "info@another-company.com"}, "email"),       # somebody else's address
    ({"website": "https://facebook.com/oak"}, "website_domain"),  # shared host: two businesses there are not one company
    ({"phone": "12"}, "phone_e164"),
])
def test_wrong_facts_are_left_out(change, field):
    assert to_lead(raw(**change), "dentist", "US")[field] is None


def test_a_local_number_belongs_to_the_country_that_was_searched():
    assert to_lead(raw(phone="020 7946 0018"), "dentist", "GB")["phone_e164"] == "+442079460018"


def test_same_name_in_two_towns_stays_two_businesses():
    a, b = (to_lead(raw(phone=None, website=None, city=c), "dentist", "US") for c in ("Austin", "Dallas"))
    assert a["fingerprint"] != b["fingerprint"]


def test_the_customer_only_pays_for_the_contact_they_asked_for():
    lead = to_lead(raw(email="info@another-company.com", phone="+15124739500"), "dentist", "US")
    assert _has(lead, "phone") and not _has(lead, "email")


@pytest.mark.parametrize("value,safe", [("=HYPERLINK(1)", False), ("@cmd", False), ("-1+cmd", False), ("+15124739500", True), ("Oak Dental", True)])
def test_export_cells_cannot_run_as_formulas(value, safe):
    assert (_cell(value) == value) is safe


def test_a_register_row_keeps_its_source_and_owner():
    from app.integrations.prod.public_registers import _row, _sources
    row = _row("brreg", "927431416", "https://example.test/927431416", "A AFRIDI", phone="45632453", owner="Ada Afridi", city="OSLO")
    lead = to_lead(row, "dentist", "NO")
    assert (lead["source"], lead["owner_name"], lead["phone_e164"], lead["raw_data"]["source_id"]) == ("brreg", "Ada Afridi", "+4745632453", "brreg:927431416")
    # State registers where one exists, and the national ones: US motor carriers, England's care directory.
    assert [f.__name__ for f in _sources("US", "PA")] == ["_pennsylvania_childcare", "motor_carriers"]
    assert [f.__name__ for f in _sources("US", "TX")] == ["motor_carriers"]
    assert "_care_quality" in [f.__name__ for f in _sources("GB", None)] and not _sources("DE", None)
