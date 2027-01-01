import asyncio

import pytest

from app.api.prod.bulk_orders_api import _cell
from app.integrations.prod import bulk_orders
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
    assert [f.__name__ for f in _sources("US", "TX")] == ["_austin_permits", "motor_carriers"]
    assert [f.__name__ for f in _sources("US", "OH")] == ["motor_carriers"]
    assert "_care_quality" in [f.__name__ for f in _sources("GB", None)] and not _sources("DE", None)


def test_chain_outlets_queue_behind_local_businesses():
    from app.integrations.prod.bulk_orders import _chains_last
    found = [(n, {"name": name, "website_domain": domain}) for n, (name, domain) in enumerate([
        ("Burger King #1", "bk.com"), ("Burger King #2", "bk.com"), ("Joe's Diner", "joes.com"), ("Burger King", None),
        ("Burger King #3", "bk.com"), ("Two Sites", "two.com"), ("Two Sites", "two.com")])] + [(7, None)]
    assert [n for n, _ in _chains_last(found)] == [2, 5, 6, 7, 0, 1, 3, 4]


@pytest.mark.parametrize("earlier", [[], [{"name": "Pearl Smile Dental", "phone": "+441614445250", "address": "3 Fog Lane, Manchester, M20 6AX"}]])
def test_one_practice_listed_with_each_of_its_dentists_is_one_lead(monkeypatch, earlier):
    saved = []

    class Table:
        def __getattr__(self, _):  # select, eq, neq, order, range: the order's earlier rows
            def chain(*a, **k):
                self.asked = True
                return self
            return chain

        def upsert(self, rows, **_):
            saved.extend(rows)
            return self

        def execute(self):
            return type("R", (), {"data": earlier if getattr(self, "asked", False) else None})()

    monkeypatch.setattr(bulk_orders, "_sb", lambda: type("Sb", (), {"table": lambda self, _: Table()})())
    at = {"phone": "0161 444 5250", "address": "3 Fog Lane, Manchester, M20 6AX", "source": "overture"}
    raws = [{**at, "id": "1", "name": "Pearl Smile", "website": "https://pearlsmile.co.uk"},
            {**at, "id": "2", "name": "A Ashtab", "email": "desk@pearlsmile.co.uk"},
            {**at, "id": "3", "name": "Other Branch", "address": "9 High St, Manchester, M1 1AA"}]
    bulk_orders._save_items({"id": "o", "vertical": "dentist", "country": "GB", "scanned": 0, "require_contact": "any"}, raws)
    state = {r["lead"]["name"]: (r["state"], r["reason"]) for r in saved}
    first = ("rejected", "duplicate") if earlier else ("waiting", None)  # an earlier page of the order may hold it
    assert state == {"Pearl Smile": first, "A Ashtab": ("rejected", "duplicate"), "Other Branch": ("waiting", None)}
    if not earlier:  # a row the order already holds is not rewritten with what a repeat knows
        assert next(r["lead"] for r in saved if r["lead"]["name"] == "Pearl Smile")["email"] == "desk@pearlsmile.co.uk"


def test_a_dead_mail_domain_never_reaches_an_order_or_the_saved_store(monkeypatch):
    from app.integrations.prod import contact_verification_mesh as mesh, routes
    from app.layers import persistence_layer

    async def mx(domain):
        return {"dead.com": [], "live.com": ["mx.live.com"], "down.com": None}[domain]  # None: the lookup failed

    monkeypatch.setenv("LEADX_DISCOVERY_DNS_CHECK", "1")
    monkeypatch.setattr(mesh, "_mx_hosts", mx)
    raws = [{"email": "a@dead.com"}, {"email": "b@live.com"}, {"email": "c@down.com"}, {"email": None}]
    ordered = []
    monkeypatch.setattr(bulk_orders, "_save_items", lambda order, rows: ordered.extend(r["email"] for r in rows))
    asyncio.run(bulk_orders._save({}, raws))
    assert ordered == [None, "b@live.com", "c@down.com", None]

    stored = []

    async def upsert(leads):
        stored.extend(x["email"] for x in leads)

    monkeypatch.setattr(persistence_layer, "upsert_global_batch", upsert)
    asyncio.run(routes.save_to_bank([{"id": "1", "name": "Dead Plumbing", "phone": "5125550100", "email": "info@dead.com",
                                      "email_filed": "info@dead.com"}], "plumber", "US"))
    assert stored == [None]
