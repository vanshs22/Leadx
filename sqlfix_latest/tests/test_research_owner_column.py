"""Lead research that finds an owner must not write it to leads_global, which has no owner_name column."""
import asyncio
import uuid
from types import SimpleNamespace

from app.crm import crm_api


class Query:
    def __init__(self, table, writes):
        self.table, self.writes = table, writes

    def __getattr__(self, name):
        def call(*args, **kwargs):
            if name in ("update", "upsert", "insert"):
                self.writes.append((self.table, args[0]))
            return self
        return call

    def execute(self):
        row = {"lead_assignments": {"id": "a", "lead_id": "g"}, "leads_global": {"id": "g", "name": "Oak Dental"}}.get(self.table)
        return SimpleNamespace(data=[row] if row else [], count=0)


def test_research_keeps_the_owner_out_of_leads_global(monkeypatch):
    writes = []

    async def research(lead):
        return {"owner_name": "Jane Roe", "website": "https://oakdental.com"}

    monkeypatch.setattr(crm_api, "_sb", lambda: SimpleNamespace(table=lambda t: Query(t, writes)))
    monkeypatch.setattr(crm_api, "assert_tenant_match", lambda ctx, tid: None)
    monkeypatch.setattr("app.integrations.prod.lead_research.deep_research_lead", research)
    monkeypatch.setattr("app.integrations.prod.suppression.drop_removed", lambda rows: None)
    asyncio.run(crm_api.research_lead(uuid.uuid4(), uuid.uuid4(), ctx=SimpleNamespace(user_id="u")))
    saved = {t: row for t, row in writes}
    assert "owner_name" not in saved["leads_global"] and saved["enrichment"]["owner_name"] == "Jane Roe"
