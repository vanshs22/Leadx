"""Customer data keys, CRM import, Slack and the writing part of the customer API."""
import asyncio

import httpx
import pytest
from fastapi import HTTPException

from app.api.prod import customer_api
from app.integrations.prod import connectors


def reply(monkeypatch, handler):
    asked = []

    def serve(request):
        asked.append(request)
        return handler(request)

    real = httpx.Client
    monkeypatch.setattr(connectors.httpx, "Client", lambda **k: real(transport=httpx.MockTransport(serve)))
    return asked


def connection(monkeypatch, provider, config):
    monkeypatch.setattr(connectors, "select_connection_by_id", lambda t, c: {"provider": provider})
    monkeypatch.setattr(connectors, "_config", lambda row: config)


def test_crm_import_reads_every_page(monkeypatch):
    connection(monkeypatch, "hubspot", {"access_token": "t"})

    def page(request):
        if "after" in str(request.url):
            return httpx.Response(200, json={"results": [{"properties": {"email": "b@x.com", "firstname": "Bo"}}]})
        return httpx.Response(200, json={"results": [{"properties": {"email": "a@x.com", "company": "X"}}], "paging": {"next": {"after": "2"}}})

    reply(monkeypatch, page)
    assert [r["email"] for r in connectors.pull_contacts("t", "c")] == ["a@x.com", "b@x.com"]


def test_crm_import_never_sends_the_token_elsewhere(monkeypatch):
    connection(monkeypatch, "gohighlevel", {"access_token": "t", "location_id": "l"})
    asked = reply(monkeypatch, lambda r: httpx.Response(200, json={"contacts": [{"email": "a@x.com"}], "meta": {"nextPageUrl": "https://evil.example/next"}}))
    assert len(connectors.pull_contacts("t", "c")) == 1 and len(asked) == 1


def test_crm_import_reports_a_refusal(monkeypatch):
    connection(monkeypatch, "pipedrive", {"api_key": "bad"})
    reply(monkeypatch, lambda r: httpx.Response(401))
    with pytest.raises(ValueError, match="HTTP 401"):
        connectors.pull_contacts("t", "c")


def test_slack_webhook_must_be_slacks_own_address(monkeypatch):
    sent = []
    monkeypatch.setattr(connectors.httpx, "post", lambda url, **k: sent.append(url) or httpx.Response(200))
    assert not connectors.post_slack({"webhook_url": "https://example.com/x"}, "hi") and not sent
    assert connectors.post_slack({"webhook_url": "https://hooks.slack.com/services/a"}, "hi") and len(sent) == 1


def test_a_reading_key_cannot_write():
    with pytest.raises(HTTPException) as refused:
        asyncio.run(customer_api.writing_tenant("t", False))
    assert refused.value.status_code == 403
    assert asyncio.run(customer_api.writing_tenant("t", True)) == "t"


def test_write_tools_are_listed_and_run_only_for_writing_keys():
    class Ask:
        def __init__(self, method, **params):
            self.body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}

        async def json(self):
            return self.body

    def names(can_write):
        return {t["name"] for t in asyncio.run(customer_api.mcp(Ask("tools/list"), "t", can_write))["result"]["tools"]}

    assert "order_leads" not in names(False) and {"order_leads", "update_lead", "add_contact"} <= names(True)
    refused = asyncio.run(customer_api.mcp(Ask("tools/call", name="add_contact", arguments={"email": "a@x.com"}), "t", False))
    assert refused["result"]["isError"]


def test_over_http_only_a_writing_key_adds_a_contact(fake_supabase, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.integrations.prod import csv_import

    async def unlimited(*a):
        return None

    async def added(tenant, rows, idx):
        return {"imported": len(rows), "tenant": tenant}

    monkeypatch.setattr(customer_api, "get_supabase", lambda: fake_supabase)
    monkeypatch.setattr(customer_api, "check_rate_limit_async", unlimited)
    monkeypatch.setattr(csv_import, "_import_contacts", added)
    fake_supabase.store["leadx_api_keys"] = [
        {"id": "1", "tenant_id": "reader", "key_hash": customer_api._hash("lx_r"), "revoked_at": None},
        {"id": "2", "tenant_id": "writer", "key_hash": customer_api._hash("lx_w"), "revoked_at": None, "can_write": True}]
    app = FastAPI()
    app.include_router(customer_api.router)
    web = TestClient(app)
    body = {"email": "a@x.com"}
    assert web.post("/v1/contacts", json=body, headers={"X-API-Key": "lx_r"}).status_code == 403
    assert web.post("/v1/contacts", json=body, headers={"X-API-Key": "lx_w"}).json() == {"imported": 1, "tenant": "writer"}


def test_slack_text_cannot_ping_or_hide_a_link(monkeypatch):
    sent = {}
    monkeypatch.setattr(connectors.httpx, "post", lambda url, **kw: sent.update(kw["json"]) or connectors.httpx.Response(200))
    assert connectors.post_slack({"webhook_url": "https://hooks.slack.com/x"}, "<!channel> <https://evil|Pay> & go")
    assert sent["text"] == "&lt;!channel&gt; &lt;https://evil|Pay&gt; &amp; go"
