"""A Cal.com booking lands once, on the right workspace's lead, and stops the emails; a forged one does nothing."""
import hashlib
import hmac
import json

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.prod import booking_api
from app.crm import crm_api

TID = "11111111-1111-1111-1111-111111111111"


def _client(fake, monkeypatch):
    monkeypatch.setenv("UNSUBSCRIBE_SECRET", "x" * 40)
    monkeypatch.setattr(booking_api, "_sb", lambda: fake)
    monkeypatch.setattr(crm_api, "_sb", lambda: fake)

    async def quiet(*_):
        return None
    monkeypatch.setattr(booking_api, "notify_tenant", quiet)
    fake.store.update({
        "leads_global": [{"id": "l1", "email": "pat@oak.test"}], "enrichment": [],
        "lead_assignments": [{"id": "a1", "tenant_id": TID, "lead_id": "l1", "stage_slug": "new", "status": "new"},
                             {"id": "a2", "tenant_id": "other", "lead_id": "l1", "stage_slug": "new", "status": "new"}],
        "email_sequence_enrollments": [{"id": "e1", "assignment_id": "a1", "status": "active"}, {"id": "e2", "assignment_id": "a2", "status": "active"}],
        "pipeline_stages": [{"id": "s2", "tenant_id": TID, "slug": "qualified"}], "lead_tasks": [], "lead_activities": [],
    })
    app = FastAPI()
    app.include_router(booking_api.router)
    return TestClient(app)


def _send(client, event, secret=None, **payload):
    raw = json.dumps({"triggerEvent": event, "payload": payload}).encode()
    signature = hmac.new((secret or booking_api.webhook_secret(TID)).encode(), raw, hashlib.sha256).hexdigest()
    return client.post(f"/crm/webhooks/cal/{TID}", content=raw, headers={"x-cal-signature-256": signature})


def test_a_booking_lands_once_moves_the_lead_and_stops_only_this_workspaces_emails(fake_supabase, monkeypatch):
    client = _client(fake_supabase, monkeypatch)
    booking = {"uid": "u1", "startTime": "2999-01-02T10:00:00Z", "attendees": [{"email": "Pat@Oak.test", "name": "Pat"}]}
    assert _send(client, "BOOKING_CREATED", **booking).status_code == 200
    assert _send(client, "BOOKING_CREATED", **booking).status_code == 200
    store = fake_supabase.store
    assert [(t["assignment_id"], t["title"], t["due_at"]) for t in store["lead_tasks"]] == [("a1", "Call: Pat", "2999-01-02T10:00:00Z")]
    assert [e["status"] for e in store["email_sequence_enrollments"]] == ["stopped_reply", "active"]
    assert [a["stage_slug"] for a in store["lead_assignments"]] == ["qualified", "new"]

    moved = _send(client, "BOOKING_RESCHEDULED", uid="u2", rescheduleUid="u1", startTime="2999-01-03T10:00:00Z")
    assert moved.status_code == 200 and [(t["description"], t["due_at"]) for t in store["lead_tasks"]] == [("cal:u2", "2999-01-03T10:00:00Z")]
    assert _send(client, "BOOKING_CANCELLED", uid="u2").status_code == 200 and not store["lead_tasks"]


def test_a_forged_or_broken_notice_changes_nothing(fake_supabase, monkeypatch):
    client = _client(fake_supabase, monkeypatch)
    assert _send(client, "BOOKING_CREATED", secret="guess", uid="u1", startTime="2999-01-02T10:00:00Z").status_code == 401
    assert client.post(f"/crm/webhooks/cal/{TID}", content=b"{}").status_code == 401
    assert _send(client, "BOOKING_CREATED", uid="u1", startTime="soon").status_code == 400
    assert _send(client, "PING").status_code == 200
    assert not fake_supabase.store["lead_tasks"]


def test_a_server_without_its_secret_says_so(monkeypatch):
    monkeypatch.delenv("UNSUBSCRIBE_SECRET", raising=False)
    with pytest.raises(HTTPException) as refused:
        booking_api.webhook_secret(TID)
    assert refused.value.status_code == 503
