from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.integrations.prod import order_delivery
from app.integrations.prod.crm_delivery import _mapped_data
from app.integrations.prod.outbound_sync import _complete


@pytest.fixture
def db(fake_supabase, monkeypatch):
    for module in ("order_delivery", "outbound_sync"):
        monkeypatch.setattr(f"app.integrations.prod.{module}._sb", lambda: fake_supabase)
    fake_supabase.store.update({
        "workflow_definitions": [],
        "integration_connections": [{"tenant_id": "t1", "provider": "webhook", "status": "connected"}],
        "lead_assignments": [{"id": f"a{i}", "tenant_id": "t1", "lead_id": f"l{i}", "tier": "A"} for i in range(8)]
        + [{"id": "other", "tenant_id": "t2", "lead_id": "l0"}],
    })
    return fake_supabase


@pytest.fixture
def pushed(monkeypatch):
    calls: list[str] = []

    async def push(tenant_id, assignment_id):
        calls.append(assignment_id)
    monkeypatch.setattr("app.integrations.prod.outbound_sync.push_assignment", push)
    return calls


@pytest.mark.asyncio
async def test_a_bulk_lead_reaches_the_connected_destination_of_its_own_customer_only(db, pushed):
    assert await order_delivery.send("t1", ["l0", "l1"]) == {"sent": 2, "failed": 0}
    assert pushed == ["a0", "a1"]


@pytest.mark.asyncio
async def test_nothing_connected_means_nothing_sent(db, pushed):
    db.store["integration_connections"].clear()
    await order_delivery.send("t1", ["l0"])
    assert pushed == []


@pytest.mark.asyncio
async def test_a_refusing_crm_is_left_alone_after_five_and_the_earlier_ones_are_retried(db, monkeypatch):
    tried, queued = [], []

    async def push(tenant_id, assignment_id):
        tried.append(assignment_id)
        raise RuntimeError("401")
    monkeypatch.setattr("app.integrations.prod.outbound_sync.push_assignment", push)
    monkeypatch.setattr("app.integrations.prod.jobs.enqueue", lambda kind, payload, **k: queued.append(payload["assignment_id"]))
    got = await order_delivery.send("t1", [f"l{i}" for i in range(8)])
    assert got["broken"] and len(tried) == 5 and queued == tried[:4]


def test_the_crm_gets_the_owner_and_the_email_found_on_the_website():
    lead = _complete({"id": "l1", "name": "Oak Dental", "email": None, "phone_e164": "+15124739500"},
                     {"email": "a@oak.com", "owner_name": "Ada May Oak", "services": []})
    assert (lead["email"], lead["phone"], lead["company_name"], lead["first_name"], lead["last_name"]) == (
        "a@oak.com", "+15124739500", "Oak Dental", "Ada", "May Oak")


@pytest.mark.parametrize("provider,company_field,phone_field", [("hubspot", "company", "phone"), ("gohighlevel", "companyName", "phone")])
def test_a_push_without_a_field_map_uses_only_names_the_crm_has(provider, company_field, phone_field):
    lead = {"name": "Oak Dental", "company_name": "Oak Dental", "phone": "+1512", "phone_e164": "+1512", "domain": "oak.com", "postal_code": "78701"}
    data = _mapped_data(SimpleNamespace(provider=provider, lead=lead, mapping={}))
    assert data[company_field] == "Oak Dental" and data[phone_field] == "+1512"
    assert not {"company_name", "phone_e164", "domain", "postal_code"} & set(data)


def test_a_saved_field_map_still_wins():
    assert _mapped_data(SimpleNamespace(provider="hubspot", lead={"name": "Oak"}, mapping={"dealname": "name"})) == {"dealname": "Oak"}


@pytest.mark.asyncio
async def test_the_export_carries_every_contact_and_the_layouts_name_their_columns(fake_supabase, monkeypatch):
    import csv
    import io

    from app.api.prod import bulk_orders_api

    fake_supabase.store.update({
        "lead_assignments": [{"id": "a1", "tenant_id": "t1", "lead_id": "l1"}],
        "enrichment": [{"lead_id": "l1", "emails": ["a@oak.com", "front@oak.com"], "services": ["Whitening"], "social_links": {"facebook": "https://fb.com/oak"}}],
    })
    monkeypatch.setattr(bulk_orders_api.bulk_orders, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(bulk_orders_api, "opted_out_emails", lambda addresses: set())
    fake_supabase.rpc = lambda name, args: SimpleNamespace(execute=lambda: SimpleNamespace(
        data=[{"id": "a1", "company": "Oak", "owner": "Ada Oak", "email": "a@oak.com"}, {"id": "a2", "company": "No Mail"}]))

    async def read(layout):
        return list(csv.DictReader(io.StringIO("".join([p async for p in bulk_orders_api._csv("t1", layout)]))))
    full = await read("full")
    assert (full[0]["other_emails"], full[0]["services"], full[0]["social_links"]) == ("front@oak.com", "Whitening", "https://fb.com/oak")
    assert [(r["email"], r["first_name"], r["last_name"]) for r in await read("instantly")] == [("a@oak.com", "Ada", "Oak")]


@pytest.mark.asyncio
async def test_one_gmail_customer_does_not_block_every_gmail_business(fake_supabase, monkeypatch):
    from app.integrations.prod import suppression

    monkeypatch.setattr(suppression, "_sb", lambda: fake_supabase)
    await suppression.upload_suppression_rows("t1", [{"email": "bob@gmail.com"}, {"email": "amy@oak.com"}])
    assert [r["domain"] for r in fake_supabase.store["suppression_list"]] == [None, "oak.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fill_in,expected", [(False, ["bulk.out", "bulk.ready"]), (True, ["bulk.out"])])
async def test_a_finished_bulk_order_is_sent_on(monkeypatch, fill_in, expected):
    from app.integrations.prod import bulk_orders

    order = {"id": "o1", "tenant_id": "t1", "status": "quota", "delivered": 3, "scanned": 3, "fill_in": fill_in,
             "fill_done": False, "fill_at": "2026-01-01"}
    queued = []
    monkeypatch.setattr(bulk_orders, "_load", lambda i: order)
    monkeypatch.setattr(bulk_orders, "_next", lambda o, kind, step, **k: queued.append((kind, k)))
    await bulk_orders.run({"order_id": "o1"})
    assert [kind for kind, _ in queued] == expected
    assert queued[0][1]["no_website"] is fill_in  # leads with a website go out once it has been read


@pytest.mark.asyncio
async def test_google_sheets_gets_one_write_for_a_group_and_nothing_twice(db, monkeypatch):
    import json

    import httpx

    from app.integrations.prod import outbound_sync

    writes: list[tuple[str, list]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/spreadsheets"):
            return httpx.Response(200, json={"spreadsheetId": "s1"})
        writes.append((str(request.url), json.loads(request.content)["values"]))
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr("app.integrations.prod.connectors.select_connection", lambda t, p: {"id": "c1"})
    monkeypatch.setattr("app.integrations.prod.connectors._config", lambda row: {"access_token": "tok"})
    monkeypatch.setattr("app.integrations.prod.google_sheets._saved", lambda connection: {})
    monkeypatch.setattr("app.integrations.prod.google_sheets._remember", lambda connection, cfg: None)
    db.store.update({"leads_global": [{"id": "l0", "name": "=Oak"}, {"id": "l1", "name": "Elm"}], "enrichment": [], "integration_deliveries": []})
    group = db.store["lead_assignments"][:2]

    await outbound_sync.push_rows("t1", group)
    await outbound_sync.push_rows("t1", group)

    assert len(writes) == 1 and "valueInputOption=RAW" in writes[0][0]
    assert [r[0] for r in writes[0][1]] == ["Company", "=Oak", "Elm"]
    assert [d["status"] for d in db.store["integration_deliveries"]] == ["delivered", "delivered"]


def test_people_from_the_website_and_from_search_are_both_kept():
    from app.integrations.prod.enricher import _decision_makers

    parsed = {"people": [{"name": "Dr. Ada Oak", "title": "Owner"}, {"name": "Bo Lee", "title": "Hygienist"}],
              "decision_makers": [{"name": "Ada Oak", "linkedin_url": "https://linkedin.com/in/ada"}, {"name": "Cy Poe", "title": "CEO"}]}
    got = _decision_makers(parsed)
    assert [p["name"] for p in got] == ["Dr. Ada Oak", "Cy Poe"] and got[0]["linkedin_url"].endswith("/ada")


@pytest.mark.asyncio
@pytest.mark.parametrize("second,queued", [(False, [["l1"]]), (True, [])])
async def test_an_unreadable_website_is_tried_once_more(monkeypatch, second, queued):
    from app.integrations.prod import deferred_enrichment
    from app.layers import enrichment_layer

    later, unread, slow_readers = [], [], []
    monkeypatch.setattr(deferred_enrichment, "_load", lambda t, ids: [{"id": "l1", "website": "https://oak.com"}])
    monkeypatch.setattr(deferred_enrichment, "_later", lambda t, ids: later.append(ids))
    monkeypatch.setattr(deferred_enrichment, "_mark_unread", unread.append)

    async def enrich(leads, **kw):
        slow_readers.append(kw["use_firecrawl"])
        return [{**leads[0], "enrichment_ok": False}]
    monkeypatch.setattr(enrichment_layer, "enrich", enrich)

    got = await deferred_enrichment.run({"tenant_id": "t1", "lead_ids": ["l1"], "second": second})

    assert got["failed"] == 1 and later == queued and unread == [["l1"]] and slow_readers == [second]


@pytest.mark.asyncio
async def test_a_step_there_was_no_time_for_is_recorded():
    from app.integrations.prod import enricher

    async def _owner_search():
        return "found"
    skipped: list[str] = []
    enricher._SKIPPED.set(skipped)
    token = enricher.set_enrich_budget(0)
    try:
        assert await enricher._within_budget(_owner_search(), need=5.0) is None
    finally:
        enricher.reset_enrich_budget(token)
    assert skipped == ["owner_search"]


def test_the_fill_report_counts_by_source_and_by_step():
    from app.api.prod.leads_api import _fill_rates

    rows = [{"leads_global": {"source": "maps"}, "enrichment_method": "crawl+pdf", "enrichment_ok": True, "email": "a@x.com"},
            {"leads_global": {"source": "maps"}, "enrichment_method": "crawl", "enrichment_ok": False, "owner_name": "Ada"}]
    got = {(r["kind"], r["name"]): r for r in _fill_rates(rows)}
    assert got[("source", "maps")] == {"kind": "source", "name": "maps", "leads": 2, "read_pct": 50, "email_pct": 50, "phone_pct": 0, "owner_pct": 50}
    assert got[("step", "crawl")]["leads"] == 2 and got[("step", "pdf")]["email_pct"] == 100


def test_needs_come_from_the_live_home_page_and_unknown_is_never_a_need():
    from app.integrations.prod.enricher import site_facts
    from app.integrations.prod.local_signals import detect_site_gaps

    page = "<html><head></head><body>" + "Family dentist. " * 40 + "<script src='https://www.googleadservices.com/x.js'></script></body></html>"
    bare = site_facts(page)
    types = {o.type for o in detect_site_gaps({**bare, "has_website": True, "has_booking": False})}
    assert types == {"no_online_booking", "slow_or_broken_site", "missing_page_basics", "ads_without_capture"}

    good = page.replace("<head></head>", '<head><meta name="viewport"><title>Oak</title><meta name="description" content="x"></head>') + "<form><input type='email'></form>"
    assert not detect_site_gaps({**site_facts(good), "has_website": True, "has_booking": True})

    assert site_facts("403 Forbidden") == {}  # could not check
    assert not detect_site_gaps({"has_website": False})  # nobody searched
    assert [o.type for o in detect_site_gaps({"has_website": False, "website_searched": True})] == ["no_website"]


@pytest.mark.asyncio
async def test_a_lead_without_the_need_is_not_assigned_and_takes_no_quota(fake_supabase, monkeypatch):
    from app.integrations.prod import offers, quality

    fake_supabase.store.update({"icp_profiles": [{"id": "i1", "offer_category": "booking"}],
                                "lead_signals": [{"lead_id": "l2", "signal_type": "no_online_booking", "expires_at": "2999-01-01"},
                                                 {"lead_id": "l1", "signal_type": "tools_in_use", "expires_at": "2999-01-01"},
                                                 {"lead_id": "l3", "signal_type": "no_online_booking", "expires_at": "2001-01-01"}]})
    monkeypatch.setattr(offers, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(quality, "get_supabase", lambda: fake_supabase)

    assert offers.required_needs("i1") == ("no_online_booking", "hiring_front_desk")
    assert offers.required_needs(None) == () and offers.required_needs("missing") == ()
    assert offers.proven("l2", ("no_online_booking",))
    for lead_id in ("l1", "l3"):  # wrong need, stale need
        got = await quality.assign_lead(lead_id, "t1", "i1", "dentist", ["TX"])
        assert got == {"assigned": False, "reason": "need_not_proven"}
    assert not fake_supabase.rpc_calls and not fake_supabase.store.get("lead_assignments")


def test_a_crm_row_carries_its_proof_and_hold_and_nothing_stale_or_of_another_customer(fake_supabase, monkeypatch):
    from app.integrations.prod import offers

    def signal(text, **more):
        return {"lead_id": "l1", "signal_type": "no_online_booking", "strength": 0.5, "text": text, "evidence": {"source_url": "https://oak.example"},
                "observed_at": "2026-01-02", "expires_at": "2999-01-01", "tenant_id": None, **more}

    fake_supabase.store.update({"lead_signals": [signal("No online booking"), signal("Old", expires_at="2001-01-01"), signal("Theirs", tenant_id="t2"),
                                                 signal("Season", signal_type="seasonal_peak")],
                                "lead_assignments": [{"id": "a1", "tenant_id": "t1", "exclusive_until": "2999-03-01"}]})
    monkeypatch.setattr(offers, "_sb", lambda: fake_supabase)
    row = offers.add_proof([{"assignment_id": "a1", "lead_id": "l1"}], "t1")[0]
    assert row["needs"] == [{"text": "No online booking", "seen": "2026-01-02", "url": "https://oak.example"}]
    assert row["held_until"] == "2999-03-01"
