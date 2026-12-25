"""The contact made from a lead carries the person's role when the website or a register gave one."""
from types import SimpleNamespace

from app.crm import crm_entities_api as api


def test_title_comes_from_the_website_then_the_register(monkeypatch):
    rows = {"enrichment": [{"raw_extraction": {"people": [{"name": "Jane Roe", "title": "Practice Owner"}]}}],
            "leads_global": [{"raw_data": {"owner_title": "Director", "owner_title_of": "Sam Pen"}}]}

    def table(name):
        query = SimpleNamespace(data=rows[name])
        query.select = query.eq = query.limit = lambda *a: query
        return query

    monkeypatch.setattr(api, "_sb", lambda: SimpleNamespace(table=table))
    monkeypatch.setattr(api, "_exec", lambda query: query)
    assert api._title_on_website("lead", "jane roe") == "Practice Owner"
    assert api._title_on_website("lead", "Sam Pen") == "Director"
    assert api._title_on_website("lead", "Ann Other") is None and api._title_on_website(None, "Jane Roe") is None
