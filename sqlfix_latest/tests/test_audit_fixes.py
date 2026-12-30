"""Fixes from the launch-readiness audit."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.prod import billing_api
from app.crm import crm_extras_api


@pytest.mark.parametrize("asked,used", [
    ("https://app.example/settings/billing?x=1", "https://app.example/settings/billing?x=1"),
    ("https://app.example.evil.test/", "https://app.example/settings/billing"),
    ("https://evil.test/", "https://app.example/settings/billing"),
    (None, "https://app.example/settings/billing"),
])
def test_billing_portal_only_returns_to_our_site(monkeypatch, asked, used):
    sent = {}

    def create(**kw):
        sent.update(kw)
        return SimpleNamespace(url="https://billing.test/s")

    monkeypatch.setenv("APP_PUBLIC_URL", "https://app.example")
    monkeypatch.setattr(billing_api, "_stripe", lambda: SimpleNamespace(billing_portal=SimpleNamespace(Session=SimpleNamespace(create=create))))
    monkeypatch.setattr(billing_api, "_billing_tenant", lambda _t: {"stripe_customer_id": "cus_1"})
    asyncio.run(billing_api.create_portal_session(billing_api.PortalRequest(return_url=asked), SimpleNamespace(tenant_id="t")))
    assert sent["return_url"] == used


def test_oauth_failure_does_not_show_the_provider_response(monkeypatch):
    import httpx
    from app.integrations.prod import connectors

    async def post(*_a, **_k):
        return httpx.Response(400, text="provider-internal-detail")

    monkeypatch.setattr(crm_extras_api, "_verify_oauth_state", lambda *_a: {"user_id": "u1"})
    monkeypatch.setattr(crm_extras_api, "_consume_oauth_state", lambda _p: None)
    monkeypatch.setattr(connectors, "oauth_config", lambda _p: {"token": "https://p.test/t", "client_id": "a", "client_secret": "b", "redirect_uri": "r"})
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(HTTPException) as err:
        asyncio.run(crm_extras_api.integration_oauth_callback("hubspot", "code", "state", SimpleNamespace(user_id="u1")))
    assert err.value.status_code == 400 and "provider-internal-detail" not in str(err.value.detail)
    with pytest.raises(HTTPException) as err:  # a link sent to someone else connects nothing
        asyncio.run(crm_extras_api.integration_oauth_callback("hubspot", "code", "state", SimpleNamespace(user_id="u2")))
    assert err.value.status_code == 403


def test_server_setup_creates_the_report_link_secret():
    """Without it, shared client reports fail on the server: production sets no other secret the code accepts."""
    script = (Path(__file__).resolve().parents[1] / "deploy" / "setup_env.sh").read_text()
    assert "\nREPORT_LINK_SECRET=$(secret)\n" in script


def test_another_site_cannot_sign_a_visitor_into_its_account(monkeypatch):
    """/auth/session has no CSRF token. What protects it: only a JSON content type is read, and a browser asks permission (CORS preflight) before another site may send one."""
    from fastapi.testclient import TestClient
    from app.api.prod import session_api
    from app.app_service import app

    async def verified(_token):
        return {"sub": "attacker", "email": "a@evil.test", "email_confirmed_at": "2026-01-01T00:00:00Z"}

    monkeypatch.setattr(session_api, "_verify_supabase_jwt", verified)
    monkeypatch.setattr(session_api, "local_validation_mode", lambda: False)
    client = TestClient(app)
    body = b'{"access_token":"attacker-token"}'
    evil = {"Origin": "https://evil.test"}

    # Everything a browser sends to another site without asking first, including a body with no type.
    for sent_type in ({}, *({"Content-Type": t} for t in ("text/plain", "text/plain; application/json", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"))):
        r = client.post("/auth/session", content=body, headers=evil | sent_type)
        assert r.status_code == 400 and "set-cookie" not in r.headers, sent_type

    # A request with cookies needs this header to name the asking site exactly; "*" is refused by browsers.
    asked = client.options("/auth/session", headers=evil | {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"})
    assert asked.headers.get("access-control-allow-origin") != "https://evil.test"

    # The portal's own sign-in, and scripts that send no Origin, still work.
    for own in ({}, {"Origin": "https://app.example"}):
        r = client.post("/auth/session", content=body, headers=own | {"Content-Type": "application/json"})
        assert r.status_code == 200 and "leadx_session=" in r.headers["set-cookie"]


@pytest.mark.parametrize("map_rows,waits", [(600, [12.0]), (3, [12.0, None])])
def test_first_delivery_does_not_wait_for_slow_sources_when_map_data_is_enough(monkeypatch, map_rows, waits):
    from app.integrations.prod import bulk_orders, routes
    asked = []

    class Query:
        def __getattr__(self, name):
            return lambda *a, **k: self

        def execute(self):
            return SimpleNamespace(data=0)

    async def nothing(*a, **k):
        return []

    async def maps_data(*a, offset=0, limit=0, **k):
        return [{"id": str(n), "source": "overture", "name": f"Map {n}", "phone": "206-555-0101"} for n in range(map_rows)]

    async def free(*a, only=(), budget=None):
        asked.append(budget)
        return []

    monkeypatch.setattr(bulk_orders, "_sb", lambda: SimpleNamespace(rpc=lambda *a: Query(), table=lambda *a: Query()))
    for name in ("_refresh_saved", "_maps_places"):
        monkeypatch.setattr(bulk_orders, name, nothing)
    monkeypatch.setattr(bulk_orders, "_used_before", lambda order: 0)
    monkeypatch.setattr(bulk_orders, "country_places", maps_data)
    monkeypatch.setattr(bulk_orders, "_save_items", lambda order, raws: None)
    monkeypatch.setattr(routes, "free_routes", free)
    monkeypatch.setattr(routes, "paid_connectors", nothing)
    monkeypatch.setattr(routes, "search_lanes", lambda *a, **k: asyncio.sleep(0, ([], False)))
    asyncio.run(bulk_orders._find({"id": "1", "requested": 10, "delivered": 0, "scanned": 0, "vertical": "plumber", "country": "US",
                                   "region": None, "city": "Seattle", "require_contact": "any"}))
    assert asked == waits


@pytest.mark.parametrize("budget,remembered", [(12.0, []), (None, [])])
def test_a_source_cut_off_early_is_asked_again(monkeypatch, budget, remembered):
    from app.integrations.prod import free_discovery, routes
    saved = []

    async def discover(industry, location, *, only=(), stats=None, budget_seconds=None):
        stats["directories"] = {"rows": 0, "timed_out": True}
        return []

    async def record(industry, source, *a, **k):
        saved.append(source)

    monkeypatch.setattr(routes, "_done_searches", lambda *a: set())
    monkeypatch.setattr(routes, "_record_global_coverage", record)
    monkeypatch.setattr(routes, "save_to_bank", lambda *a: asyncio.sleep(0))
    monkeypatch.setattr(free_discovery, "discover_free", discover)
    asyncio.run(routes.free_routes("dentist", "US", "CO", "Denver", only=("directories",), budget=budget))
    assert saved == remembered


def test_one_slow_website_does_not_hold_back_the_others(monkeypatch):
    from app.integrations.prod import deferred_enrichment
    from app.layers import enrichment_layer, persistence_layer
    saved = []
    leads = [{"id": str(n), "website": f"https://s{n}.test/"} for n in range(20)]

    async def enrich(group, **_kw):
        if group[0]["id"] == "0":  # finishes only after every other lead is saved
            for _ in range(500):
                if len(saved) == 19:
                    break
                await asyncio.sleep(0.01)
        return [{**x, "enrichment_ok": True} for x in group]

    async def upsert(items):
        saved.extend(lead_id for lead_id, _lead in items)

    monkeypatch.setattr(deferred_enrichment, "_load", lambda *a: leads)
    monkeypatch.setattr(enrichment_layer, "enrich", enrich)
    monkeypatch.setattr(persistence_layer, "upsert_enrichment_batch", upsert)
    got = asyncio.run(deferred_enrichment.run({"tenant_id": "t", "lead_ids": [x["id"] for x in leads]}))
    assert got["enriched"] == 20 and saved[-1] == "0"


@pytest.mark.parametrize("city,read", [(None, [("CO", ["Denver", "Boulder"], {"budget": 900.0})]), ("Denver", [])])
def test_the_background_search_reads_the_town_directories_in_full(monkeypatch, city, read):
    from app.integrations.prod import bulk_orders, routes
    asked = []

    class Query:
        def __getattr__(self, name):
            return lambda *a, **k: self

        def execute(self):
            return SimpleNamespace(data=[{"city": "denver"}, {"city": "Boulder"}, {"city": "Denver"}, {"city": None}])

    async def nothing(*a, **k):
        return []

    async def towns(industry, country, region, names, **kw):
        asked.append((region, names, kw))
        return []

    monkeypatch.setattr(bulk_orders, "_load", lambda _id: {"id": "1", "vertical": "dentist", "country": "US", "region": "CO", "city": city})
    monkeypatch.setattr(bulk_orders, "_sb", lambda: SimpleNamespace(table=lambda *a: Query()))
    for name in ("free_routes", "paid_connectors"):
        monkeypatch.setattr(routes, name, nothing)
    monkeypatch.setattr(routes, "town_directories", towns)
    monkeypatch.setattr(routes, "search_lanes", lambda *a, **k: asyncio.sleep(0, ([], False)))
    asyncio.run(bulk_orders.sweep({"order_id": "1"}))
    assert asked == read


def test_a_group_of_read_leads_is_saved_in_a_few_requests_with_the_email_verdict(monkeypatch):
    from app.integrations.prod import evidence_graph, suppression
    from app.layers import persistence_layer
    calls = []

    class Query:
        def __init__(self, table):
            self.table = table

        def __getattr__(self, name):
            def call(*args, **_kw):
                if name in ("upsert", "insert", "update"):
                    calls.append((self.table, name, args[0]))
                return self
            return call

        def execute(self):
            return SimpleNamespace(data=[])

    sb = SimpleNamespace(table=Query)
    monkeypatch.setattr(persistence_layer, "get_supabase", lambda: sb)
    monkeypatch.setattr(evidence_graph, "_sb", lambda: sb)
    monkeypatch.setattr(suppression, "drop_removed", lambda *a: None)
    leads = [(str(n), {"owner_name": "Ana Diaz", "email": "ana@oak.com" if n == 0 else None, "enrichment_ok": True}) for n in range(40)]
    asyncio.run(persistence_layer.upsert_enrichment_batch(leads))
    assert [(t, op) for t, op, _ in calls] == [("enrichment", "upsert"), ("leads_global", "update"), ("leads_global", "update"), ("data_lineage", "insert")]
    assert calls[1][2]["email"] == "ana@oak.com" and calls[1][2]["email_status"] and calls[1][2]["email_verified_at"]
    assert {row["entity_id"] for row in calls[3][2]} == {str(n) for n in range(40)}


def test_a_site_closed_to_automated_readers_is_not_read(monkeypatch):
    from app.integrations.prod import enricher, enrichment_mesh
    asked = []

    async def fetch(url, **kwargs):
        asked.append(url)
        return {"ok": True, "html": "User-agent: *\nDisallow: /" if url.endswith("/robots.txt") else "<a href='mailto:a@closed.example'>a</a>"}

    async def public(url):
        return None

    monkeypatch.setattr(enricher, "fetch_scrapling", fetch)
    monkeypatch.setattr(enrichment_mesh, "fetch_scrapling", fetch)
    monkeypatch.setattr(enrichment_mesh, "assert_public_url", public)

    one = asyncio.run(enricher.enrich_one("https://closed.example", use_crawl4ai=False, use_firecrawl=False))
    text, meta = asyncio.run(enrichment_mesh._fetch_free_site("https://closed.example", use_crawl4ai=False))

    assert one["error"] == "robots_disallowed" and not one.get("email")
    assert (text, meta["error"]) == ("", "robots_disallowed")
    assert asked and all(u.endswith("/robots.txt") for u in asked)


def test_the_inbox_server_must_prove_who_it_is(monkeypatch):
    import imaplib
    import ssl

    from app.integrations.prod import imap_inbound
    seen = {}

    class Server:
        def __init__(self, host, port, ssl_context=None, timeout=None):
            seen["tls"] = ssl_context

        def login(self, *a):
            pass

    monkeypatch.setattr(imaplib, "IMAP4_SSL", Server)
    imap_inbound._open({"imap_host": "mail.example.com", "user": "u", "password": "p"})
    assert seen["tls"].verify_mode == ssl.CERT_REQUIRED and seen["tls"].check_hostname
