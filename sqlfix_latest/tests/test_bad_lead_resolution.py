from __future__ import annotations

import pytest

from app.integrations.prod import qa
from app.integrations.prod.contact_state import email_level


@pytest.mark.asyncio
async def test_confirmed_dead_email_invalidates_shared_lead_and_credits(fake_supabase, monkeypatch):
    monkeypatch.setattr(qa, "get_supabase", lambda: fake_supabase)
    fake_supabase.store.update({
        "bad_lead_reports": [{"id": "r1", "reason": "dead_email", "lead_id": "l1", "status": "open"},
                             {"id": "r2", "reason": "wrong_number", "lead_id": "l2", "status": "open"}],
        "leads_global": [{"id": "l1", "email": "a@x.com", "email_status": "valid"}, {"id": "l2", "email": "b@x.com", "email_status": "valid"}],
    })
    credited = []

    async def credit(tenant, assignment, kind, detail): credited.append(kind)
    monkeypatch.setattr("app.integrations.prod.credits.credit_dead_contact", credit)

    await qa.resolve_bad_lead("r1", tenant_id="t1", assignment_id="a1")
    await qa.resolve_bad_lead("r2", tenant_id="t1", assignment_id="a2")
    status = {r["id"]: r["email_status"] for r in fake_supabase.rows("leads_global")}
    assert status == {"l1": "invalid", "l2": "valid"}  # a wrong phone number must not touch the email
    assert credited == ["manual", "manual"]
    assert email_level({"email": "a@x.com", "email_status": "invalid", "email_valid": True}) is None

    await qa.resolve_bad_lead("r2", credit=False)  # rejected reports change nothing
    assert credited == ["manual", "manual"]
