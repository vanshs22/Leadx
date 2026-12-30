"""Ask a website a question, confidence and disagreements on contacts, and the recheck after a bad lead."""
import asyncio

from app.integrations.prod import enricher, llm_copy, qa, site_question
from app.integrations.prod.lead_facts import build_facts

PAGE = "<html><head></head><body><p>We offer 24/7 emergency plumbing in Austin.</p><script>var x='emergency';</script><a href='tel:+1'>call</a></body></html>"


def site(monkeypatch, reply=None):
    async def allowed(url):
        return True

    async def fetch(url, **k):
        return {"ok": True, "html": PAGE}

    async def complete(prompt, system=None):
        return reply or {"ok": False}

    monkeypatch.setattr(enricher, "home_allowed", allowed)
    monkeypatch.setattr(enricher, "fetch_scrapling", fetch)
    monkeypatch.setattr(llm_copy, "complete", complete)


def test_an_answer_always_carries_a_line_from_the_page(monkeypatch):
    site(monkeypatch)
    got = asyncio.run(site_question.ask("oak.com", "Do they offer emergency plumbing?"))
    assert got["quote"] == "We offer 24/7 emergency plumbing in Austin." and got["page"] == "https://oak.com"
    assert asyncio.run(site_question.ask("oak.com", "Do they install solar panels?"))["answer"] == "not found"


def test_a_line_the_model_made_up_is_thrown_away(monkeypatch):
    site(monkeypatch, {"ok": True, "text": '{"answer": "yes", "quote": "We install solar panels."}'})
    assert asyncio.run(site_question.ask("oak.com", "Solar?")) == {"answer": "not found", "quote": None, "page": None}


def test_facts_carry_confidence_and_say_when_the_site_shows_another_number():
    raw = {"field_evidence": {"phones": [{"value": "+15125550111", "page": "https://oak.com"}]}}
    facts = build_facts({"phone": "+15125550999"}, {"raw_extraction": raw})
    assert {p["confidence"] for p in facts["phones"]} == {0.8, 0.4}
    assert facts["conflicts"] == [{"field": "phone", "kept": "+15125550999", "other": "+15125550111"}] and not facts["unconfirmed"]
    assert build_facts({"phone": "+15125550999"}, None)["unconfirmed"]


def test_one_report_cannot_close_a_business_that_still_answers(fake_supabase, monkeypatch):
    monkeypatch.setattr(qa, "get_supabase", lambda: fake_supabase)
    fake_supabase.store["leads_global"] = [{"id": "l1", "website": "https://oak.com", "email": None}]
    fake_supabase.store["bad_lead_reports"] = [{"lead_id": "l1", "tenant_id": "a", "reason": "closed"}]
    site(monkeypatch)
    assert asyncio.run(qa.recheck_bad_lead("l1", "closed"))["changed"] == []
    fake_supabase.store["bad_lead_reports"].append({"lead_id": "l1", "tenant_id": "b", "reason": "closed"})
    assert asyncio.run(qa.recheck_bad_lead("l1", "closed"))["changed"] == ["business_status"]
