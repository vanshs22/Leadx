import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.integrations.prod import buying_signals as bs
from app.integrations.prod import city_records as cr
from app.integrations.prod import free_discovery as fd

_REAL = httpx.AsyncClient


def _days_ago(n):
    return (datetime.now(timezone.utc) - timedelta(days=n)).isoformat()


@pytest.fixture
def web(monkeypatch):
    """Serve canned answers; anything not listed fails the test's request instead of reaching the internet."""
    seen, answers = [], {}

    def handler(request):
        seen.append(str(request.url))
        for part, answer in answers.items():
            if part in str(request.url):
                return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, json=answer)
        return httpx.Response(500)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _REAL(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "transport"}))
    monkeypatch.setattr(bs, "_cache", {})
    return answers, seen


def test_owner_names_are_people_never_companies():
    assert cr.person("KRIEG, JASON D") == "Jason D Krieg"
    assert cr.person("Baker Renee", last_first=True) == "Renee Baker"
    for company in ("SOLA NAILS LLC", "Enwove, Inc.", "MILK + HONEY HOLDINGS, LLC", "Golden Dragon", "", None):
        assert cr.person(company) is None
    assert cr.person("PETIT, JOSEPH", business="Petit, Joseph") is None


def test_chicago_joins_the_owner_and_the_first_licence_date(web):
    answers, seen = web
    answers["r5kz-chrr"] = [{"account_number": "7", "site_number": "1", "doing_business_as_name": "AMY'S HAIR LLC", "legal_name": "AMY LLC", "address": "1 W MAIN ST", "zip_code": "60601", "first": "2026-01-02T00:00:00.000"}]
    answers["ezma-pppn"] = [{"account_number": "7", "owner_first_name": "BO", "owner_last_name": "SMITH", "owner_title": "SECRETARY"},
                            {"account_number": "7", "owner_first_name": "AMY", "owner_last_name": "LEE", "owner_title": "OWNER"}]
    row = asyncio.run(cr.city_records("hair salon", "Chicago, IL"))[0]
    assert (row["name"], row["owner_name"], row["owner_title"], row["opened_at"][:10]) == ("Amy's Hair LLC", "Amy Lee", "Owner", "2026-01-02")
    assert row["address"] == "1 W Main St, Chicago, IL 60601"


def test_a_place_without_a_dataset_makes_no_request_and_a_dead_source_is_reported(web):
    _, seen = web
    assert asyncio.run(cr.city_records("dentist", "Denver, CO")) == [] and asyncio.run(cr.city_records("dentist", "usa")) == [] and not seen
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(cr.city_records("dentist", "San Francisco, CA"))


def test_place_names_cannot_change_the_query(web):
    answers, seen = web
    answers["7358-krk7"] = []
    asyncio.run(cr.city_records("hair salon", "O'Brien, TX"))
    assert "O%27%27BRIEN" in seen[0]


def test_licence_records_add_owners_before_the_first_rows_are_streamed(monkeypatch):
    async def overture(i, l):
        return [{"name": "Glow Salon", "phone": "+13125550142", "website": "https://glow.example", "id": "o1", "address": "1 Main St, Chicago, IL 60601"}]

    async def records(i, l):
        await asyncio.sleep(0.2)  # slower than the map source
        return [{"name": "Glow Salon LLC", "owner_name": "Amy Lee", "opened_at": _days_ago(900), "address": "1 Main St, Chicago, IL 60601", "id": "c1"},
                {"name": "Old Unconfirmed Salon", "opened_at": _days_ago(900), "address": "9 Oak St, Chicago, IL 60601", "id": "c2"},
                {"name": "Brand New Salon", "opened_at": _days_ago(10), "address": "7 Elm St, Chicago, IL 60601", "id": "c3"}]
    monkeypatch.setattr(fd, "SOURCES", {"overture": overture, "city_records": records})
    monkeypatch.setenv("LEADX_FREE_SOURCES", "overture,city_records")
    monkeypatch.setenv("LEADX_DISCOVERY_DNS_CHECK", "0")
    streamed = []

    async def on_rows(rows):
        streamed.extend(rows)
    rows = asyncio.run(fd.discover_free("hair salon", "Chicago, IL", on_rows=on_rows))
    for result in (rows, streamed):
        assert {r["name"]: r.get("owner_name") for r in result} == {"Glow Salon": "Amy Lee", "Brand New Salon": None}


def test_jobs_are_read_only_from_boards_the_site_links_to():
    html = ('<a href="https://boards.greenhouse.io/acme/jobs/1">Jobs</a><script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>'
            '<script type="application/ld+json">{"@graph":[{"@type":"JobPosting","title":"Receptionist","datePosted":"2026-12-01"}]}</script><script type="application/ld+json">{broken</script>')
    found = bs.hiring_from_html(html)
    assert found["boards"] == [["greenhouse", "acme"]] and found["postings"][0]["title"] == "Receptionist"
    assert bs.hiring_from_html("<p>greenhouse gas report</p>") == {}


def test_signals_are_dated_sourced_and_one_per_reason(web):
    answers, _ = web
    answers["boards-api.greenhouse.io"] = {"jobs": [{"title": f"Account Executive {n}", "first_published": _days_ago(n), "absolute_url": f"https://x/{n}"} for n in range(1, 30)] + [{"title": "Sales lead", "first_published": _days_ago(400)}]}
    answers["rdap.verisign.com"] = {"events": [{"eventAction": "registration", "eventDate": _days_ago(20)}]}
    lead = {"website_domain": "acme.com", "why_now": ["Uses Boulevard"], "raw_extraction": {"hiring": {"boards": [["greenhouse", "acme"]]}}}
    asyncio.run(bs.attach(lead))
    assert sorted(s["signal_type"] for s in lead["buying_signals"]) == ["hiring_sales", "new_website"]
    assert lead["why_now"][-1] == "Uses Boulevard" and len(lead["why_now"]) == 3
    row = bs.rows_for_db("L1", lead)[0]
    assert row["lead_id"] == "L1" and row["source"] and row["observed_at"] and "tenant_id" not in row


def test_a_failing_source_leaves_the_lead_untouched(web):
    lead = {"website_domain": "acme.com", "raw_extraction": {"hiring": {"boards": [["lever", "acme"]]}}}
    assert asyncio.run(bs.attach(dict(lead))) == lead


def test_an_old_business_is_not_called_new(web):
    lead = {"opened_at": _days_ago(4000)}
    assert "buying_signals" not in asyncio.run(bs.attach(lead))


def test_a_listing_with_email_and_phone_is_still_enriched(monkeypatch):
    """Regression: map listings with both contacts were treated as already enriched, so their website was never opened."""
    from app.layers import enrichment_layer as layer
    monkeypatch.setenv("LOCAL_VALIDATION_MODE", "false")
    monkeypatch.setenv("LEADX_PAID_ENRICH_FIELDS", "email,phone")
    monkeypatch.setenv("LEADX_BUYING_SIGNALS", "0")
    calls = []

    async def free(lead, **kw):
        calls.append("free")
        return {"patch": {"owner_name": "Amy Lee"}, "audit": {}}

    async def deep(leads, **kw):
        calls.append("deep")
        return leads
    monkeypatch.setattr(layer, "enrich_intelligent", free)
    monkeypatch.setattr(layer, "enrich_batch", deep)
    listing = {"name": "Glow", "website": "https://glow.example", "email": "hi@glow.example", "phone": "+13125550142", "email_source": "overture"}
    row = asyncio.run(layer.enrich([listing]))[0]
    assert calls == ["free", "deep"] and row["owner_name"] == "Amy Lee"


def test_free_stage_without_findings_leaves_the_outcome_open(monkeypatch):
    from app.integrations.prod import enrichment_mesh as mesh
    from app.integrations.prod import discovery_runtime
    monkeypatch.setattr(discovery_runtime, "local_validation_mode", lambda: False)
    monkeypatch.setenv("LEADX_PAID_FALLBACK", "never")

    async def run(patch):
        async def free(lead, **kw):
            return {"patch": patch, "audit": {}}
        monkeypatch.setattr(mesh, "enrich_with_free_mesh", free)
        return (await mesh.enrich_intelligent({"website": "https://a.example"}))["patch"]
    assert "enrichment_ok" not in asyncio.run(run({"website_domain": "a.example"}))
    assert asyncio.run(run({"email": "hi@a.example"}))["enrichment_ok"] is True


def test_titles_are_not_people():
    from app.integrations.prod.waterfall import validate_name
    assert not validate_name("Okerlund Owner")[0] and not validate_name("Meet Our Team")[0]
    assert validate_name("Dr. Ana O'Neil")[0]


def test_crawl_order_mixes_page_kinds_before_repeating_one():
    from app.integrations.prod.enricher import _crawl_order
    b = "https://a.example"
    urls = [f"{b}/services/s{i}" for i in range(6)] + [f"{b}/contact", f"{b}/about", f"{b}/about/tour/x", f"{b}/about/y/z"]
    order = _crawl_order(urls)
    assert sorted(order) == sorted(urls)
    assert order[0] == f"{b}/contact" and order.index(f"{b}/services/s1") < order.index(f"{b}/about/y/z")
