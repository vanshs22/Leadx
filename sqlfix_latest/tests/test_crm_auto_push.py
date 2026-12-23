from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.integrations.prod import outbound_sync


@pytest.fixture
def db(fake_supabase, monkeypatch):
    monkeypatch.setattr(outbound_sync, "_sb", lambda: fake_supabase)
    fake_supabase.store.update({
        "lead_assignments": [{"id": "a1", "tenant_id": "t1", "lead_id": "l1", "tier": "A"}],
        "leads_global": [{"id": "l1", "name": "Acme"}],
        "integration_field_maps": [], "integration_deliveries": [],
        "integration_connections": [{"tenant_id": "t1", "provider": "hubspot", "status": "connected"},
                                    {"tenant_id": "t1", "provider": "pipedrive", "status": "connected"},
                                    {"tenant_id": "t1", "provider": "gmail", "status": "connected"}],
    })
    return fake_supabase


@pytest.mark.asyncio
async def test_connected_crm_is_pushed_without_a_field_map_and_opt_out_is_respected(db, monkeypatch):
    db.store["integration_field_maps"].append({"tenant_id": "t1", "provider": "pipedrive", "mapping": {}, "auto_push": False})
    pushed: list[str] = []

    async def fake_delivery(request, cfg):
        pushed.append(request.provider if hasattr(request, "provider") else request["provider"])
        return SimpleNamespace(ok=True, status_code=201, external_id="x1", safe_error_detail=None, safe_error_code=None,
                               provider_operation_id="op", as_dict=lambda: {"ok": True})
    monkeypatch.setattr("app.integrations.prod.connectors.select_connection", lambda t, p: {"provider": p, "config": {}})
    monkeypatch.setattr("app.integrations.prod.connectors._config", lambda row: {})
    monkeypatch.setattr("app.integrations.prod.crm_delivery.execute_crm_delivery", fake_delivery)
    monkeypatch.setattr("app.integrations.prod.crm_delivery.make_request", lambda **k: SimpleNamespace(provider=k["provider"]))
    await outbound_sync.push_assignment("t1", "a1")
    assert pushed == ["hubspot"]  # pipedrive opted out; gmail is not a push destination


def test_enqueue_only_when_something_is_connected(db, monkeypatch):
    queued: list = []
    monkeypatch.setattr("app.integrations.prod.jobs.enqueue", lambda kind, payload, **k: queued.append((kind, payload)))
    outbound_sync.enqueue_push("t1", "a1")
    assert queued == [("integration.push_assignment", {"tenant_id": "t1", "assignment_id": "a1"})]
    db.store["integration_connections"].clear()
    outbound_sync.enqueue_push("t1", "a2")
    assert len(queued) == 1
