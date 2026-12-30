"""Results count each emailed business once, under the need it was written to about, for this workspace only."""
from app.api.prod import results_api
from app.middleware.auth import TenantContext

TID = "11111111-1111-1111-1111-111111111111"


def test_counts_per_need(fake_supabase, monkeypatch):
    monkeypatch.setattr(results_api, "_sb", lambda: fake_supabase)
    fake_supabase.store.update({
        "autonomous_campaigns": [{"id": "c1", "tenant_id": TID}, {"id": "c2", "tenant_id": "other"}],
        "campaign_email_copies": [
            {"campaign_id": "c1", "step_number": 1, "assignment_id": a, "evidence": {"need": need}, "created_at": "2999-01-01"}
            for a, need in (("a1", "no_website"), ("a2", "no_website"), ("a3", "hiring"))
        ] + [{"campaign_id": "c2", "step_number": 1, "assignment_id": "x", "evidence": {"need": "hiring"}, "created_at": "2999-01-01"}],
        "email_sends": [{"tenant_id": TID, "assignment_id": a, "status": "sent"} for a in ("a1", "a1", "a2")] + [{"tenant_id": TID, "assignment_id": "a3", "status": "failed"}],
        "email_replies": [{"tenant_id": TID, "assignment_id": "a1", "category": "positive"}, {"tenant_id": TID, "assignment_id": "a2", "category": "opt_out"}],
        "lead_tasks": [{"tenant_id": TID, "assignment_id": "a1", "description": "cal:u1"}, {"tenant_id": TID, "assignment_id": "a2", "description": "ring back"}],
        "lead_assignments": [{"tenant_id": TID, "id": "a1", "status": "won"}],
    })
    got = results_api.results_by_need(TID, TenantContext(tenant_id=TID, user_id="u", role="viewer"))
    assert got == {"needs": [{"need": "no_website", "sent": 2, "replied": 1, "positive": 1, "calls": 1, "won": 1}]}
