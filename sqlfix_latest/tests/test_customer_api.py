"""API keys, the read API and the assistant endpoint."""
import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.prod import customer_api as api


class _Req:
    def __init__(self, headers=None, body=None):
        self.headers, self._body = headers or {}, body

    async def json(self):
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body


@pytest.fixture
def workspace(fake_supabase, monkeypatch):
    tenant = str(uuid4())
    monkeypatch.setattr(api, "get_supabase", lambda: fake_supabase)

    async def unlimited(*a):
        return None
    monkeypatch.setattr(api, "check_rate_limit_async", unlimited)
    fake_supabase.store["leadx_api_keys"] = [{"id": "k1", "tenant_id": tenant, "key_hash": api._hash("lx_good"), "revoked_at": None}]
    fake_supabase.store["tenants"] = [{"id": tenant, "plan": "growth", "leads_per_month_limit": 500}]
    return tenant


def _tenant(headers):
    return asyncio.run(api.key_tenant(_Req(headers)))


def test_a_key_opens_only_its_own_workspace(workspace, fake_supabase):
    assert _tenant({"x-api-key": "lx_good"}) == workspace
    assert _tenant({"authorization": "Bearer lx_good"}) == workspace
    for headers in ({}, {"x-api-key": "lx_wrong"}, {"authorization": "Bearer a.jwt.token"}):
        with pytest.raises(HTTPException) as e:
            _tenant(headers)
        assert e.value.status_code == 401
    fake_supabase.store["leadx_api_keys"][0]["revoked_at"] = "2026-01-01"
    with pytest.raises(HTTPException):
        _tenant({"x-api-key": "lx_good"})


def test_a_member_cannot_make_keys(workspace):
    ctx = SimpleNamespace(tenant_id=workspace, role="member")
    with pytest.raises(HTTPException) as e:
        asyncio.run(api.create_key(workspace, api.KeyRequest(), ctx))
    assert e.value.status_code == 403


def test_only_the_hash_of_a_new_key_is_stored(workspace, fake_supabase):
    ctx = SimpleNamespace(tenant_id=workspace, role="owner")
    key = asyncio.run(api.create_key(workspace, api.KeyRequest(label="crm"), ctx))["key"]
    assert key.startswith("lx_") and key not in json.dumps(fake_supabase.store["leadx_api_keys"], default=str)


def _rpc(body, tenant):
    return asyncio.run(api.mcp(_Req(body=body), tenant))


def test_assistant_endpoint(workspace):
    assert _rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, workspace)["result"]["serverInfo"]["name"] == "leadx"
    assert [t["name"] for t in _rpc({"id": 2, "method": "tools/list"}, workspace)["result"]["tools"]] == ["list_leads", "usage"]
    used = _rpc({"id": 3, "method": "tools/call", "params": {"name": "usage"}}, workspace)["result"]["content"][0]["text"]
    assert json.loads(used)["remaining"] == 500
    assert _rpc({"method": "notifications/initialized"}, workspace).status_code == 202
    assert _rpc({"id": 4, "method": "tools/call", "params": {"name": "delete_everything"}}, workspace)["error"]["code"] == -32601
    assert _rpc("not json", workspace)["error"]["code"] == -32600
