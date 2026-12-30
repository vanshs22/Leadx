"""With a proxy set up every read goes through it; without one everything is direct; a broken proxy never means direct."""
import asyncio
import base64
import re
from pathlib import Path

import pytest

from app.integrations.prod import egress, geonix_client, job_handlers, net_safety

PROXY = "http://user:p%40ss@gw.example:8000"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("LEADX_DIRECTORY_PROXY", "GEONIX_API_KEY", "LEADX_PROXY_MB_PER_DAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SUPABASE_URL", "https://db.example.com")
    monkeypatch.setattr(egress, "_down_until", 0.0)
    monkeypatch.setattr(egress, "_refusals", {})
    monkeypatch.setattr(egress, "_alerted", {})
    monkeypatch.setattr(egress, "_used", {"day": None, "bytes": 0})
    geonix_client.reset_state()


def test_direct_only_when_no_proxy_is_set_up():
    assert egress.proxy_for("https://shop.example.org/contact") is None
    assert egress.ready() and egress.status() == {"configured": False}


def test_every_site_goes_through_the_proxy_and_own_accounts_do_not(monkeypatch):
    monkeypatch.setenv("LEADX_DIRECTORY_PROXY", PROXY)
    for url in ("https://shop.example.org", "https://www.linkedin.com/company/x", "https://overpass-api.de/api/interpreter"):
        assert egress.proxy_for(url) == PROXY
    for url in ("https://google.serper.dev/search", "https://db.example.com/rest/v1/x", "http://searxng:8080/search",
                "http://127.0.0.1:8001/health", "https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/x"):
        assert egress.proxy_for(url) is None
    assert egress.browser_proxy("https://shop.example.org") == {"server": "http://gw.example:8000", "username": "user", "password": "p@ss"}


def test_each_site_gets_its_own_address_and_a_new_one_after_a_refusal(monkeypatch):
    monkeypatch.setenv("LEADX_DIRECTORY_PROXY", "http://acct_s_{session}:pw@gw.example:8000")
    first, other = egress.proxy_for("https://a.example.org/1"), egress.proxy_for("https://b.example.org/")
    assert first != other and egress.proxy_for("https://a.example.org/2") == first
    egress.refused("https://a.example.org/1")
    assert egress.proxy_for("https://a.example.org/2") != first


def test_a_broken_proxy_never_falls_back_to_direct(monkeypatch):
    monkeypatch.setenv("GEONIX_API_KEY", "k" * 20)
    monkeypatch.setattr(geonix_client, "gateway_url", lambda: "")
    with pytest.raises(egress.ProxyDown):
        egress.proxy_for("https://shop.example.org")
    assert not egress.ready()

    async def read():
        async with egress.client(timeout=5) as client:
            await client.get("https://shop.example.org")

    with pytest.raises(egress.ProxyDown):
        asyncio.run(read())

    async def public(_url):
        return None

    monkeypatch.setattr(net_safety, "assert_public_url", public)
    response, error = asyncio.run(net_safety.safe_get("https://shop.example.org"))
    assert response is None and error != "blocked:dns_failure"  # a paused proxy must not read as a vanished website


def test_the_daily_cap_stops_reading(monkeypatch):
    monkeypatch.setenv("LEADX_DIRECTORY_PROXY", PROXY)
    monkeypatch.setenv("LEADX_PROXY_MB_PER_DAY", "1")
    assert egress.ready()
    egress.count(1_000_001)
    assert not egress.ready()


def test_no_reader_builds_its_own_client():
    """A new module that talks to the web must use ``egress.client``, or be one that only calls our own accounts."""
    own_accounts = {"alerts", "connectors", "contact_verification_mesh", "crm_delivery", "data_keys", "doc_templates",
                    "email_outreach", "first_touch", "geonix_client", "google_sheets", "inbound_email", "llm_copy",
                    "mailboxes", "nowpayments", "outbound_sync", "provider_adapters", "razorpay", "ses_events",
                    "talking_points", "unsubscribe", "web_search", "webhooks", "egress"}
    call = re.compile(r"httpx\.(AsyncClient|Client|get|post|request|stream)\((?![^\n]*proxy=)")
    found = {p.stem: [m.group(1) for m in call.finditer(p.read_text())]
             for p in Path("app/integrations/prod").glob("*.py") if p.stem not in own_accounts}
    found = {name: calls for name, calls in found.items() if calls}
    # the map file listing (bulk download, always direct) and the Amazon signing certificate
    assert found == {"open_data": ["get", "get"], "net_safety": ["AsyncClient"]}, found


def test_the_forwarder_sends_other_containers_through_the_proxy(monkeypatch):
    seen: list[bytes] = []

    async def public(_url):
        return None

    async def upstream(reader, writer):
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        writer.close()

    async def ask(port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT search.example.org:443 HTTP/1.1\r\nHost: search.example.org:443\r\n\r\n")
        answer = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        return answer

    async def run():
        fake = await asyncio.start_server(upstream, "127.0.0.1", 0)
        monkeypatch.setenv("LEADX_DIRECTORY_PROXY", f"http://user:pw@127.0.0.1:{fake.sockets[0].getsockname()[1]}")
        forwarder = await egress.serve_forwarder(0, "127.0.0.1")
        port = forwarder.sockets[0].getsockname()[1]
        good = await ask(port)
        monkeypatch.setattr(egress, "_down_until", float("inf"))
        down = await ask(port)
        forwarder.close()
        fake.close()
        return good, down

    monkeypatch.setattr(net_safety, "assert_public_url", public)
    good, down = asyncio.run(run())
    assert b"200 Connection established" in good and b"502" in down
    assert len(seen) == 1 and b"Proxy-Authorization: Basic " + base64.b64encode(b"user:pw") in seen[0]


def test_site_reading_jobs_wait_while_the_proxy_is_down(monkeypatch):
    from app import worker
    from app.integrations.prod import jobs
    assert job_handlers.READS_SITES <= set(job_handlers.registered_kinds())
    asked: list = []

    def claim(_worker, kinds):
        asked.append(kinds)
        worker._shutdown.set()

    monkeypatch.setattr(jobs, "claim_next", claim)
    monkeypatch.setattr(egress, "ready", lambda: False)
    worker._shutdown.clear()
    try:
        asyncio.run(worker._loop(1, None))
    finally:
        worker._shutdown.clear()
    assert asked and "webhooks.deliver" in asked[0] and not job_handlers.READS_SITES & set(asked[0])
