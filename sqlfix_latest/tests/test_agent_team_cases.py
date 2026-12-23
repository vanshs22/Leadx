"""50 lead shapes through each of the six agents: each run finishes, stays in its workspace and calls no paid provider."""
import asyncio
import itertools
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.prod import agents_api
from app.integrations.prod import agent_runtime, agent_team

SHAPES = list(itertools.product(
    ["Acme Dental", "O'Brien & Sons Plumbing LLC", "Café Ünïcode", "x" * 200, ""],   # name
    [None, "info@acme.test"],                                                       # email
    [None, "https://acme.test"],                                                    # website
    [None, "+15125550100", "n/a"],                                                  # phone
))[:50]


def _lead(i):
    name, email, website, phone = SHAPES[i]
    return {"id": f"lead-{i}", "name": name, "email": email, "website": website, "phone_normalized": phone,
            "city": "Austin", "category": "dentist", "rating": None if i % 3 else 4.6, "review_count": i}


@pytest.fixture
def world(fake_supabase, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_sb", lambda: fake_supabase)

    async def research(lead, allow_paid=True):
        assert allow_paid is False, "the team screen must not spend provider credit"
        return dict(lead)

    async def noop(*a, **k):
        return None
    monkeypatch.setattr("app.integrations.prod.lead_research.deep_research_lead", research)
    monkeypatch.setattr("app.layers.persistence_layer.upsert_enrichment", noop)
    monkeypatch.setattr("app.layers.persistence_layer.record_evidence", noop)
    monkeypatch.setattr(agent_runtime, "_lead", lambda lead_id, tenant_id, **k: _lead(int(lead_id.split("-")[1])))
    return fake_supabase


@pytest.mark.parametrize("member", list(agent_team.TEAM))
@pytest.mark.parametrize("i", range(50))
def test_member_handles_lead_shape(world, member, i):
    tenant = str(uuid4())
    if member == "finder":  # no run button: finding goes through an order
        assert member not in agent_team.RUN
        return
    tool, on_leads, data = agent_team.RUN[member]
    run = {"id": str(uuid4()), "tenant_id": tenant, "agent_id": tool,
           "input_data": {**data, **({"lead_ids": [f"lead-{i}"]} if on_leads else {"days": i + 1})}}
    out = asyncio.run(agent_runtime.execute_agent_task(run))
    assert out["ok"] and out["run_id"] == run["id"]
    if on_leads:
        assert len(out["result"].get("lead_ids", [])) <= 1
    assert all(r.get("tenant_id") in (None, tenant) for rows in world.store.values() for r in rows if isinstance(r, dict))


def test_run_button_takes_ten_newest_leads_of_this_workspace_only(world, monkeypatch):
    tenant, other = str(uuid4()), str(uuid4())
    world.store["lead_assignments"] = [{"id": f"a{n}", "tenant_id": tenant, "lead_id": f"l{n:02d}", "delivered_at": f"2026-01-{n:02d}"} for n in range(1, 15)]
    world.store["lead_assignments"].append({"id": "x", "tenant_id": other, "lead_id": "theirs", "delivered_at": "2026-02-01"})
    monkeypatch.setattr("app.memory.supabase_client.get_supabase", lambda: world)
    monkeypatch.setattr("app.integrations.prod.agents.list_runs", lambda *a: [])
    seen = []
    monkeypatch.setattr(agents_api, "run_agent", lambda t, req, ctx: seen.append(req) or {"ok": True})
    ctx = SimpleNamespace(tenant_id=tenant, role="member")
    agents_api.run_member(tenant, "researcher", ctx)
    assert seen[0].input_data["lead_ids"] == [f"l{n:02d}" for n in range(14, 4, -1)] and seen[0].input_data["allow_paid"] is False
    with pytest.raises(HTTPException) as e:
        agents_api.run_member(tenant, "researcher", SimpleNamespace(tenant_id=tenant, role="viewer"))
    assert e.value.status_code == 403
