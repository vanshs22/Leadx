"""A removal request clears the person from the records that workspace was given, and from no others."""
import asyncio
from types import SimpleNamespace

from app.integrations.prod import data_rights, suppression


class Query:
    def __init__(self, rows):
        self.rows, self.filters, self.change = rows, [], None

    def select(self, *_):
        return self

    def update(self, change):
        self.change = change
        return self

    def eq(self, column, value):
        self.filters.append(lambda r: (r["raw_extraction"].get("email_guess") if "->>" in column else r.get(column)) == value)
        return self

    ilike = eq

    def in_(self, column, values):
        self.filters.append(lambda r: r.get(column) in values)
        return self

    def execute(self):
        hit = [r for r in self.rows if all(f(r) for f in self.filters)]
        for r in hit:
            r.update(self.change or {})
        return SimpleNamespace(data=[dict(r) for r in hit])


def record(lead_id, **kw):
    return {"lead_id": lead_id, "email": None, "emails": [], "owner_name": "Jane Roe",
            "raw_extraction": {"people": [{"name": "Jane Roe", "title": "Owner"}], "phones": ["1"]}, **kw}


def test_erasure_clears_names_and_guesses_only_on_leads_the_workspace_holds(monkeypatch):
    mine = record("a", email="jane@oak.com", emails=["jane@oak.com", "info@oak.com"])
    guessed = record("b", raw_extraction={"email_guess": "jane@oak.com", "phones": ["2"]})
    other = record("c", email="jane@oak.com")
    tables = {"contacts": [], "enrichment": [mine, guessed, other], "leads_global": [{"id": "a", "email": "jane@oak.com"}],
              "social_enrichment": [{"lead_id": "a", "decision_maker_name": "Jane Roe", "decision_makers": []}],
              "lead_assignments": [{"tenant_id": "t", "lead_id": "a"}, {"tenant_id": "t", "lead_id": "b"}]}
    monkeypatch.setattr(data_rights, "_sb", lambda: SimpleNamespace(table=lambda name: Query(tables[name])))
    opted = []

    async def opt_out(**kw):
        opted.append(kw["email"])

    monkeypatch.setattr(suppression, "add_global_opt_out", opt_out)
    assert asyncio.run(data_rights.delete_contact_pii("t", "Jane@oak.com"))["ok"]
    assert (mine["email"], mine["emails"], mine["owner_name"], mine["raw_extraction"]) == (None, ["info@oak.com"], None, {"phones": ["1"]})
    assert guessed["raw_extraction"] == {"phones": ["2"]} and guessed["owner_name"] is None
    assert other["owner_name"] == "Jane Roe" and tables["leads_global"][0]["email"] is None
    assert opted == ["jane@oak.com"] and tables["social_enrichment"][0]["decision_maker_name"] is None
