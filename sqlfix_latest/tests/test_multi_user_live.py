"""Several people work in one workspace: no silent overwrites, read-only viewers, fresh snapshots, a live socket after reload."""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.crm import crm_api, crm_entities_api, crm_extras_api
from app.integrations.prod import crm_projection, quality
from app.middleware import auth

T, A, B, C, ROW = (str(uuid.uuid4()) for _ in range(5))


@pytest.fixture
def client(fake_supabase, monkeypatch):
    role = {"role": "member"}
    app = FastAPI()
    for module in (crm_api, crm_entities_api, crm_extras_api):
        monkeypatch.setattr(module, "_sb", lambda: fake_supabase, raising=False)
        app.include_router(module.router)
    app.dependency_overrides[auth.require_tenant] = lambda: auth.TenantContext(T, "user-1", role["role"])
    fake_supabase.store.update({
        "deal_stages": [{"id": s, "tenant_id": T, "name": s[:4], "slug": "s", "position": i} for i, s in enumerate((A, B, C))],
        "pipeline_stages": [{"id": s, "tenant_id": T, "name": s[:4], "slug": "s", "position": i} for i, s in enumerate((A, B, C))],
        "deals": [{"id": ROW, "tenant_id": T, "title": "Deal", "stage_id": B, "status": "open"}],
        "lead_assignments": [{"id": ROW, "tenant_id": T, "lead_id": "l1", "stage_id": B}],
    })
    c = TestClient(app)
    c.role = role
    return c


@pytest.mark.parametrize("table,url", [("deals", f"/crm/{T}/deals/{ROW}/stage"), ("lead_assignments", f"/crm/{T}/leads/{ROW}/stage")])
def test_moving_a_card_someone_else_moved_is_refused(client, fake_supabase, table, url):
    stale = client.post(url, json={"stage_id": C, "from_stage_id": A})
    assert stale.status_code == 409 and fake_supabase.rows(table)[0]["stage_id"] == B
    assert client.post(url, json={"stage_id": C, "from_stage_id": B}).status_code == 200
    assert fake_supabase.rows(table)[0]["stage_id"] == C
    assert client.post(url, json={"stage_id": C, "from_stage_id": B}).status_code == 200  # both wanted the same stage


def test_viewer_reads_but_cannot_change_the_crm(client, fake_supabase):
    client.role["role"] = "viewer"
    assert client.get(f"/crm/{T}/deals/{ROW}").status_code == 200
    assert client.patch(f"/crm/{T}/deals/{ROW}", json={"title": "x"}).status_code == 403
    assert client.patch(f"/crm/{T}/leads/{ROW}", json={"priority": "high"}).status_code == 403
    assert client.post(f"/crm/{T}/views", json={"name": "v"}).status_code == 403
    assert client.post(f"/crm/{T}/notifications/read", json={"ids": []}).status_code != 403
    assert fake_supabase.rows("deals")[0]["title"] == "Deal"


def test_entity_write_drops_the_dashboard_snapshot_and_names_the_user(client, fake_supabase):
    crm_api._DASHBOARD_CACHE[T] = (time.monotonic() + 60, {"old": True})
    assert client.patch(f"/crm/{T}/deals/{ROW}", json={"title": "New"}).status_code == 200
    assert T not in crm_api._DASHBOARD_CACHE
    assert fake_supabase.rows("leadx_event_log")[-1]["actor_id"] == "user-1"
    client.patch(f"/crm/{T}/leads/{ROW}", json={"priority": "high"})
    assert fake_supabase.rows("lead_activities")[-1]["actor_id"] == "user-1"


def test_screens_reload_later_than_the_snapshot_cache_expires():
    import re
    from pathlib import Path
    source = (Path(__file__).parents[1] / "lead-crm-portal/lib/crmRealtime.ts").read_text()
    settle = int(re.search(r"REFRESH_SETTLE_MS = (\d+)", source).group(1))
    assert settle > 1000 * max(crm_api._DASHBOARD_CACHE_SECONDS, crm_api._CRM_LIST_CACHE_SECONDS)


@pytest.mark.parametrize("row,assigned,reason", [
    ({"status": "new", "crm_status": "pending"}, True, "idempotent_replay"),
    ({"status": "new", "crm_status": "saved"}, True, "idempotent_replay"),
    ({"status": "rejected", "crm_status": "saved"}, False, "rejected_by_client"),
])
async def test_assignment_replay(fake_supabase, monkeypatch, row, assigned, reason):
    fake_supabase.store["lead_assignments"] = [{"id": "a1", "lead_id": "l1", "tenant_id": "t1", **row}]

    async def project(*_a):
        return {"crm_saved": True, "company_id": "c1", "contact_id": "p1"}
    monkeypatch.setattr(crm_projection, "project_assignment_to_crm", project)
    out = await quality.assign_lead("l1", "t1", None, "dental", [])
    assert (out["assigned"], out["reason"]) == (assigned, reason)
    if row["crm_status"] == "pending":
        assert fake_supabase.rows("lead_assignments")[0]["crm_company_id"] == "c1"


async def test_failed_crm_save_is_not_reported_as_delivered(fake_supabase, monkeypatch):
    fake_supabase.store["lead_assignments"] = [{"id": "a1", "lead_id": "l1", "tenant_id": "t1", "status": "new", "crm_status": "pending"}]

    async def project(*_a):
        raise RuntimeError("down")
    monkeypatch.setattr(crm_projection, "project_assignment_to_crm", project)
    out = await quality.assign_lead("l1", "t1", None, "dental", [])
    assert (out["assigned"], out["reason"]) == (False, "crm_pending")
    assert fake_supabase.rows("lead_assignments")[0]["crm_status"] == "retryable"


async def test_live_token_needs_a_valid_session_and_is_never_cached(monkeypatch):
    from fastapi import Response
    from app.api.prod import session_api

    async def verify(token):
        if token != "good":
            raise RuntimeError("bad")
        return {"sub": "u", "exp": 123}
    monkeypatch.setattr(session_api, "_verify_supabase_jwt", verify)
    monkeypatch.setattr(session_api, "local_validation_mode", lambda: False)
    response = Response()
    out = await session_api.live_token(SimpleNamespace(cookies={session_api.ACCESS_COOKIE: "good"}, headers={}, client=None), response)
    assert out == {"token": "good", "expires_at": 123} and response.headers["cache-control"] == "no-store"
    for cookies in ({}, {session_api.ACCESS_COOKIE: "bad"}):
        with pytest.raises(HTTPException) as err:
            await session_api.live_token(SimpleNamespace(cookies=cookies), response)
        assert err.value.status_code == 401
