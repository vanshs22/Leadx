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
