"""Open registers: one table, one reader."""
import asyncio

import pytest

from app.integrations.prod import city_records, public_registers as pr, registries


def read(monkeypatch, source, industry, city="", rows=()):
    asked = []

    async def fake(c, host, dataset, **query):
        asked.append(query)
        return list(rows)

    monkeypatch.setattr(pr, "_get", fake)
    return asyncio.run(pr._open_register(source)(None, industry, city, 100)), asked


def test_a_trade_is_searched_and_a_named_trade_beats_the_word_contractor(monkeypatch):
    _, asked = read(monkeypatch, "or_contractors", "roofing contractor")
    assert "'%ROOF%'" in asked[0]["where"] and "%CONTRACTOR%" not in asked[0]["where"]
    _, asked = read(monkeypatch, "or_contractors", "contractor")  # every row in a contractor register
    assert asked[0]["where"] == "state='OR'"


def test_a_builders_register_is_not_asked_for_other_businesses(monkeypatch):
    got, asked = read(monkeypatch, "or_contractors", "dentist")
    assert got == [] and asked == []


def test_a_city_register_only_answers_for_its_city_and_keeps_the_start_date(monkeypatch):
    row = {"case_number": "1", "business_name": "ACME PLUMBING", "business_address": "1 MAIN ST, ORLANDO, FL", "phone": "(321)888-2526",
           "business_owner_name": "JOHN EISENHUT", "business_open_date": "2023-09-29T00:00:00.000"}
    got, _ = read(monkeypatch, "orlando", "plumber", "Orlando", [row])
    assert got[0]["street"] == "1 Main St" and got[0]["city"] == "Orlando" and got[0]["owner_name"] == "John Eisenhut"
    assert got[0]["opened_at"].startswith("2023-09-29")
    assert read(monkeypatch, "orlando", "plumber", "Miami", [row])[0] == []


def test_permit_registers_are_grouped_so_a_contractor_appears_once(monkeypatch):
    _, asked = read(monkeypatch, "austin_permits", "plumber")
    assert asked[0]["group"] == "contractor_company_name" and "issue_date > '20" in asked[0]["where"]


def test_pubs_are_not_returned_for_barbers():
    assert asyncio.run(pr._uk_food(None, "barber", "Leeds", 10)) == []


def test_new_york_licence_types_per_trade(monkeypatch):
    asked = []

    async def fake(c, host, dataset, **query):
        asked.append(query["where"])
        return []

    monkeypatch.setattr(city_records, "_get", fake)
    for trade in ("electrician", "general contractor", "roofing contractor"):
        asyncio.run(city_records._new_york_city_plumbers(None, trade, "New York", 10))
    assert len(asked) == 2 and "ELECTRICAL CONTRACTOR" in asked[0] and "GENERAL CONTRACTOR" in asked[1]


def test_weekly_check_names_the_register_that_failed(monkeypatch):
    async def fake(c, host, dataset, **query):
        if host == "data.nola.gov":
            raise ValueError("gone")
        return []

    monkeypatch.setattr(pr, "_get", fake)
    got = asyncio.run(pr.check_registers())
    assert got["new_orleans"] == "ValueError" and got["orlando"] == ""


def test_california_file_is_read_by_class_city_and_status_newest_first(monkeypatch, tmp_path):
    head = "LicenseNo,BusinessName,FullBusinessName,MailingAddress,City,ZIPCode,BusinessPhone,BusinessType,IssueDate,PrimaryStatus,Classifications(s)\n"
    (tmp_path / "cslb-licences.csv").write_text(head
                                               + "1,EISENHUT JOHN,JOHN EISENHUT,1 A ST,FRESNO,93701,(559) 222 0101,Sole Owner,01/10/2015,CLEAR,C36\n"
                                               + "2,NEW PIPES INC,,2 B ST,FRESNO,93701,(559) 222 0102,Corporation,03/02/2026,CLEAR,B| C-36\n"
                                               + "3,OLD PIPES,,3 C ST,FRESNO,93701,(559) 222 0103,Corporation,03/02/2016,Work Comp Susp,C36\n"
                                               + "4,SPARKY,,4 D ST,FRESNO,93701,(559) 222 0104,Corporation,03/02/2016,CLEAR,C10\n")
    monkeypatch.setenv("LEADX_PLACES_DIR", str(tmp_path))
    got = asyncio.run(pr._california_contractors(None, "plumbers", "Fresno", 10))
    assert [r["id"] for r in got] == ["2", "1"]
    assert got[1]["owner_name"] == "John Eisenhut" and got[0]["owner_name"] is None
    assert [r["id"] for r in asyncio.run(pr._california_contractors(None, "plumbers", "Fresno", 1))] == ["2"]
    assert asyncio.run(pr._california_contractors(None, "dentist", "Fresno", 10)) == []


def test_a_just_opened_order_keeps_only_recent_licences(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.integrations.prod import bulk_orders

    recent = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
    saved = []

    async def zone(*a, **k):
        return None

    async def routes_found(*a, **k):
        assert k["just_opened"]
        return [{"id": "new", "opened_at": recent}, {"id": "old", "opened_at": "2019-01-01"}, {"id": "unknown"}]

    class Table:
        def __getattr__(self, name):
            return lambda *a, **k: self

    monkeypatch.setattr(bulk_orders.area, "resolve", zone)
    monkeypatch.setattr(bulk_orders.routes, "free_routes", routes_found)
    monkeypatch.setattr(bulk_orders, "_inside", lambda order, row, zone: True)
    monkeypatch.setattr(bulk_orders, "_save_items", lambda order, rows: saved.extend(r["id"] for r in rows))
    monkeypatch.setattr(bulk_orders, "_sb", lambda: Table())
    order = {"id": "o1", "vertical": "plumber", "country": "US", "region": "FL", "city": "Orlando", "opened_within_days": 180, "requested": 5, "delivered": 0}
    got = asyncio.run(bulk_orders._find(order))
    assert saved == ["new"] and got["status"] == "delivering" and got["source_done"]


def test_florida_licence_list_names_the_holder_of_a_business_already_found(monkeypatch, tmp_path):
    def line(person, business, city, zipcode, status='"C","A"'):
        return f'"06","CFC","{person}","{business}","","1 A ST","","","{city}","FL","{zipcode}","23","001",{status},"","","","","","CFC001",""\n'

    (tmp_path / "fl-licences.csv").write_text(line("PEREZ, ANA M", "FLOW RIGHT PLUMBING, LLC", "MIAMI", "33101-1234")
                                              + line("GONE, GUY", "OLD PIPES INC", "MIAMI", "33101", '"C","I"')
                                              + line("ONE, AMY", "TWO HOLDERS LLC", "TAMPA", "33602")
                                              + line("OTHER, BOB", "TWO HOLDERS LLC", "TAMPA", "33602"))
    monkeypatch.setenv("LEADX_PLACES_DIR", str(tmp_path))
    rows = [{"name": "Flow Right Plumbing", "region": "US-FL", "postcode": "33101"},
            {"name": "Flow Right Plumbing LLC", "region": "FL", "city": "Miami"},
            {"name": "Flow Right Plumbing", "region": "TX", "postcode": "33101"},
            {"name": "Flow Right Plumbing", "region": "FL", "postcode": "33101", "owner_name": "Kept Name"},
            {"name": "Old Pipes", "region": "FL", "postcode": "33101"},
            {"name": "Two Holders", "region": "FL", "postcode": "33602"}]
    pr.add_florida_owners(rows)
    assert [r.get("owner_name") for r in rows] == ["Ana M Perez", "Ana M Perez", None, "Kept Name", None, None]
    assert rows[0]["owner_title"] == "licence holder" and len(rows) == 6


@pytest.mark.parametrize("value,owner", [
    ("Jordan Hvac", None), ("Thermal Solutions", None), ("Crescent Historic Renovations", None),
    ("Lipa Airconditioning And Heati", None), ("Just-in-time Mechanical Contra", None), ("Civic Theatre Operating Compan", None),
    ("Heather Heath", "Heather Heath"), ("Kenneth Lewis", "Kenneth Lewis"), ("Harris Glen J", "Glen J Harris"),
    ("Herkes Sr. Robert R", "Robert R Herkes Sr"), ("James B Wheat", "James B Wheat"),
    ("City Of New Orleans", None), ("Gng Incorporated", None), ("Professional Automotive Servic", None), ("Business Some LLC", None),
])
def test_an_owner_column_that_holds_a_company_names_nobody(value, owner):
    assert pr._named(value, "Some Business LLC") == owner


@pytest.mark.parametrize("title,named", [("Owner", True), ("Office Manager", True), (None, True), ("Credentialing Specialist", False),
                                          ("VP, Revenue Cycle", False), ("Insurance Coordinator", False), ("RCM", False)])
def test_a_billing_clerk_in_nppes_is_not_the_owner(title, named):
    row = registries._nppes_row({"number": 1, "basic": {"organization_name": "A Dental", "status": "A", "authorized_official_first_name": "PAT",
                                                        "authorized_official_last_name": "LEE", "authorized_official_title_or_position": title},
                                 "addresses": [{"address_purpose": "LOCATION", "city": "AUSTIN", "state": "TX"}]})
    assert (row["owner_name"] == "Pat Lee") is named and (named or row["owner_title"] is None)
