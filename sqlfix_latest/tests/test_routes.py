"""The route registry: every lane covered once, search results turned into businesses with no page titles slipping in."""
import asyncio

import pytest

from app.integrations.prod import routes
from app.integrations.prod.discovery_catalog import DISCOVERY_LANES, DISCOVERY_SOURCES
from app.integrations.prod.intensive_discovery import SOURCE_LANES


def test_every_lane_belongs_to_exactly_one_search():
    covered = [lane for lanes in routes.lanes_by_search().values() for lane in lanes]
    web = {s.name for s in DISCOVERY_SOURCES if s.mode == "web_domain"}
    expected = [x.name for x in SOURCE_LANES] + [x["lane_id"] for x in DISCOVERY_LANES if x["source"] in web]
    assert sorted(covered) == sorted(expected)
    assert len(covered) > len(routes.lanes_by_search()) > 1000


def _result(title, snippet="", link="https://www.yelp.com/biz/bright-smiles-austin"):
    return {"title": title, "snippet": snippet, "link": link}


def test_a_profile_with_a_phone_becomes_a_business():
    got = routes.business(_result("Bright Smiles Dental - Austin, TX - Yelp", "123 Oak St, Austin. Call (512) 555-0188."), "dentist", "US", "TX", "Austin")
    assert (got["name"], got["phone"], got["source"], got["website"]) == ("Bright Smiles Dental", "(512) 555-0188", "search:yelp.com", None)


@pytest.mark.parametrize("title,snippet", [
    ("THE BEST 10 Dentists in Austin, TX - Yelp", "Call (512) 555-0188"),
    ("Dentists in Austin, TX | Yellow Pages", "Austin (512) 555-0188"),
    ("Dentist Jobs in Austin", "Austin (512) 555-0188"),
    ("Bright Smiles Dental - Yelp", "A dentist in Austin. No number here."),
    ("Bright Smiles Dental - Yelp", "Dallas clinic, (214) 555-0188"),
])
def test_lists_adverts_and_pages_without_a_contact_or_the_town_are_not_leads(title, snippet):
    assert routes.business(_result(title, snippet, "https://example.com/x"), "dentist", "US", "TX", "Austin") is None


def test_uk_numbers_and_social_profiles():
    got = routes.business(_result("Harley Smile Clinic (@harleysmile) • Instagram", "London dentist. 020 7946 0991",
                                  "https://www.instagram.com/harleysmile/"), "dentist", "GB", None, "London")
    assert got["name"] == "Harley Smile Clinic" and got["phone"] == "020 7946 0991" and got["socials"]


def test_a_directory_helpline_is_dropped():
    rows = [{"name": n, "phone": "800 555 0100"} for n in "abc"] + [{"name": "d", "phone": "512 555 0188"}]
    assert [r["name"] for r in routes.drop_shared_phones(rows)] == ["d"]


def _fake(monkeypatch, search, done=()):
    saved, remembered = [], []

    async def record(vertical, source, location, query, **kw):
        remembered.append(query)

    async def save(rows, industry, country):
        saved.extend(rows)

    async def no_lists(urls, *a):
        return []

    async def has_key(provider):
        return True

    monkeypatch.setattr(routes, "has_key", has_key)
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    monkeypatch.setattr(routes, "_done_searches", lambda *a: set(done) | {q.strip().lower() for q in remembered})
    monkeypatch.setattr(routes, "_record_global_coverage", record)
    monkeypatch.setattr(routes, "save_to_bank", save)
    monkeypatch.setattr(routes, "_read_lists", no_lists)
    monkeypatch.setattr(routes, "_search", search)
    return saved, remembered


def test_a_batch_remembers_what_it_searched_and_skips_it_next_time(monkeypatch):
    async def search(q):
        return []

    _, remembered = _fake(monkeypatch, search)
    _, more = asyncio.run(routes.search_lanes("dentist", "US", "TX", "Austin"))
    assert more and len(remembered) == 40
    _, second = _fake(monkeypatch, search, done={q.strip().lower() for q in remembered})
    asyncio.run(routes.search_lanes("dentist", "US", "TX", "Austin"))
    assert len(second) == 40 and not set(second) & set(remembered)


def test_a_failing_search_service_is_not_remembered_and_stops(monkeypatch):
    async def search(q):
        raise RuntimeError("Not enough credits")

    _, remembered = _fake(monkeypatch, search)
    assert asyncio.run(routes.search_lanes("dentist", "US", "TX", "Austin")) == ([], False)
    assert remembered == []


def test_a_memory_that_cannot_be_written_stops_the_searching(monkeypatch):
    async def search(q):
        return []

    _fake(monkeypatch, search)

    async def lost(*a, **kw):
        return None

    monkeypatch.setattr(routes, "_record_global_coverage", lost)
    assert asyncio.run(routes.search_lanes("dentist", "US", "TX", "Austin")) == ([], False)


def test_memory_is_read_past_one_thousand_rows():
    pages = []

    class Query:
        def order(self, *_):
            return self

        def range(self, a, b):
            pages.append((a, b))
            self.data = [{"n": n} for n in range(a, min(b + 1, 1500))]
            return self

        def execute(self):
            return self

    assert len(routes._all(Query)) == 1500 and pages == [(0, 999), (1000, 1999)]


def test_report_says_what_each_route_did():
    rows = [{"source": "lane_search", "query_key": 'site:yelp.com "dentist" "austin, tx"', "raw_found": 3, "runs": 1},
            {"source": "lane_search", "query_key": "site:bbb.org dentist austin, tx", "raw_found": 0, "runs": 1},
            {"source": "route:osm", "query_key": "all", "raw_found": 0, "runs": 1, "last_error": "403 blocked"}]
    lines = {x["route"]: x for x in routes.report(rows, {"SERPER_API_KEY": "k"})}
    assert lines["yelp.com"]["status"] == "works" and lines["yelp.com"]["found"] == 3
    assert lines["bbb.org"]["status"] == "no results"
    assert lines["osm"]["status"] == "blocked"
    assert lines["companies_house"]["status"] == "needs key"
    assert lines["manta.com"]["status"] == "not run yet"
    assert lines["manta.com"]["lanes"] >= 4
    assert {x["status"] for x in routes.report([], {})} >= {"needs key", "not run yet"}


def test_the_healthcare_register_answers_for_a_whole_state(monkeypatch):
    from app.integrations.prod import registries
    asked = []

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params):
            asked.append(params)
            return type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: {"results": []}})()

    monkeypatch.setattr(registries.httpx, "AsyncClient", Client)
    asyncio.run(registries.nppes_organizations("dentist", "TX, United States"))
    assert asked and asked[0]["state"] == "TX" and "city" not in asked[0]
    asked.clear()
    asyncio.run(registries.nppes_organizations("dentist", "London, United Kingdom"))
    assert not asked


def test_the_motor_carrier_census_gives_officer_and_contact_for_trucking_only(monkeypatch):
    from app.integrations.prod import public_registers as pr
    asked = []

    async def socrata(c, host, dataset, where, order, limit):
        asked.append(where)
        return [{"dot_number": "7", "legal_name": "LONE STAR HAULING LLC", "phone": "5125550101", "email_address": "ops@lonestarhauling.com",
                 "company_officer_1": "MARIA LOPEZ", "phy_city": "AUSTIN", "phy_state": "TX"}]

    monkeypatch.setattr(pr, "_socrata", socrata)
    (row,) = asyncio.run(pr.register_places("trucking", "US", "TX", "Austin"))
    assert (row["source"], row["owner_name"], row["email"], row["region"]) == ("fmcsa", "Maria Lopez", "ops@lonestarhauling.com", "TX")
    assert "phy_state='TX'" in asked[0]
    asked.clear()
    assert asyncio.run(pr.register_places("dentist", "US", "TX")) == [] and asked == []


def test_a_campaign_place_is_read_as_town_and_state_and_gives_canonical_leads(monkeypatch):
    asked = []

    async def lanes(industry, country, region, city):
        asked.append((country, region, city))
        return [{"id": "1", "source": "search:yell.com", "name": "Oak Dental", "phone": "(512) 555-0101", "city": city, "region": region}], False

    monkeypatch.setattr(routes, "search_lanes", lanes)
    (lead,) = asyncio.run(routes.search_location("dentist", "Austin, TX"))
    for location in ("New Jersey", "Austin, TX, United States", "Leeds, United Kingdom"):
        asyncio.run(routes.search_location("dentist", location))
    assert asked == [("US", "TX", "Austin"), ("US", "NJ", None), ("US", "TX", "Austin"), ("GB", None, "Leeds")]
    assert (lead["company_name"], lead["phone"], lead["source_mode"]) == ("Oak Dental", "+15125550101", "serper")


def test_a_lane_failure_leaves_the_rest_of_discovery_alone(monkeypatch):
    async def boom(*a):
        raise RuntimeError("down")

    monkeypatch.setattr(routes, "search_lanes", boom)
    assert asyncio.run(routes.search_location("dentist", "Austin, TX")) == []


def test_no_paid_search_when_the_operator_switched_paid_calls_off(monkeypatch):
    async def has_key(provider):
        return True

    monkeypatch.setattr(routes, "has_key", has_key)
    monkeypatch.setattr(routes, "searxng_url", lambda: None)
    assert asyncio.run(routes.search_ready())
    monkeypatch.setenv("LEADX_PAID_FALLBACK", "never")
    assert not asyncio.run(routes.search_ready())
    assert asyncio.run(routes.search_location("dentist", "Austin, TX", allow_paid_fallback=False)) == []


def test_companies_house_gives_the_serving_director_and_nothing_private(monkeypatch):
    from app.integrations.prod import registries
    replies = {
        "/search/companies": {"items": [{"title": "OAK DENTAL LTD", "company_number": "01", "company_status": "active",
                                         "address": {"locality": "Leeds"}}]},
        "/company/01/officers": {"items": [
            {"officer_role": "director", "name": "OLD, Ann", "resigned_on": "2020-01-01"},
            {"officer_role": "secretary", "name": "PEN, Sam"},
            {"officer_role": "director", "name": "SHAH, Priya", "date_of_birth": {"month": 3}, "address": {"premises": "9"}}]},
    }

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params):
            body = replies[url.split("gov.uk", 1)[1]]
            return type("R", (), {"status_code": 200, "raise_for_status": lambda s: None, "json": lambda s: body})()

    monkeypatch.setattr(registries.httpx, "AsyncClient", Client)
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "test")
    (row,) = asyncio.run(registries.companies_house("dentist", "Leeds, United Kingdom"))
    assert (row["owner_name"], row["owner_title"]) == ("Priya Shah", "Director")
    assert not {"date_of_birth", "month"} & set(row) and "9" not in row["address"]


def test_the_care_directory_gives_english_dentists_of_the_town(monkeypatch):
    from app.integrations.prod import public_registers as pr
    rows = [{"Name": "Oak Dental", "Address": "1 High St,Leeds", "Service types": "Dentist", "Phone number": "01134960000",
             "Service's website (if available)": "https://oakdental.co.uk", "CQC Location ID (for office use only)": "1-1"},
            {"Name": "Borough Dental", "Address": "2 Road,Chislehurst", "Service types": "Dentist", "Region": "London",
             "CQC Location ID (for office use only)": "1-2"},
            {"Name": "Oak Care", "Address": "3 Road,Leeds", "Service types": "Nursing homes", "CQC Location ID (for office use only)": "1-3"}]

    async def directory(c):
        return rows

    monkeypatch.setattr(pr, "_cqc_directory", directory)

    def names(industry, city):
        return [r["name"] for r in asyncio.run(pr.register_places(industry, "GB", None, city)) if r["source"] == "cqc"]

    assert names("dentists", "Leeds") == ["Oak Dental"] and names("dentist", "London") == ["Borough Dental"]
    assert names("care home", "Leeds") == ["Oak Care"] and names("plumber", "Leeds") == []


def test_a_failed_release_lookup_takes_the_newest_release_that_still_exists(monkeypatch):
    from app.integrations.prod import open_data

    class Down:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            raise OSError("down")

        async def __aexit__(self, *a):
            return False

    listing = "<Prefix>release/2027-01-20.0/</Prefix><Prefix>release/2027-02-17.0/</Prefix>"
    monkeypatch.delenv("OVERTURE_RELEASE", raising=False)
    monkeypatch.setattr(open_data.httpx, "AsyncClient", Down)
    monkeypatch.setattr(open_data.httpx, "get", lambda *a, **kw: type("R", (), {"raise_for_status": lambda s: None, "text": listing})())
    monkeypatch.setattr(open_data, "_release_cache", {})
    assert asyncio.run(open_data.latest_release()) == "2027-02-17.0"
