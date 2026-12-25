"""An owner with no found address gets a guess kept apart from the email, so outreach never writes to it."""
import asyncio

from app.integrations.prod import deferred_enrichment as job


def test_a_guess_never_lands_in_the_email_field(monkeypatch):
    saved = {}

    async def enrich(leads, **kw):
        return [{**lead, "enrichment_ok": True, "owner_name": "Jane Roe"} for lead in leads]

    async def guess(lead, field):
        return {"value": "jane.roe@oakdental.com", "confidence": 0.4}

    async def upsert(lead_id, lead):
        saved[lead_id] = lead

    monkeypatch.setattr(job, "_load", lambda tenant, ids: [{"id": "1", "website": "https://oakdental.com"}])
    monkeypatch.setattr("app.layers.enrichment_layer.enrich", enrich)
    monkeypatch.setattr("app.integrations.prod.waterfall_providers.email_pattern_guess", guess)
    monkeypatch.setattr("app.layers.persistence_layer.upsert_enrichment", upsert)
    asyncio.run(job.run({"tenant_id": "t", "lead_ids": ["1"]}))
    assert not saved["1"].get("email") and saved["1"]["raw_extraction"]["email_guess"] == "jane.roe@oakdental.com"
