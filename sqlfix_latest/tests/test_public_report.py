"""A shared report shows the agency's brand and never says which workspace made it."""
from app.integrations.prod import crm_intelligence


def test_report_carries_brand_not_owner(fake_supabase, monkeypatch):
    monkeypatch.setattr(crm_intelligence, "_sb", lambda: fake_supabase)
    fake_supabase.store.update({
        "prospect_audits": [{"id": "r1", "tenant_id": "t1", "public_token": "tok", "status": "published", "sections": {}, "title": "Oak"}],
        "tenants": [{"id": "t1", "brand_name": "North Studio", "brand_logo_url": "javascript:alert(1)"}],
    })
    got = crm_intelligence.public_audit("tok")
    assert got["brand"]["name"] == "North Studio" and got["brand"]["logo_url"] == "" and "tenant_id" not in got
    assert crm_intelligence.public_audit("other") is None
