import pytest

from app.integrations.prod import llm_copy, research_question as rq

PAGES = [("https://a.com/", "Welcome. We offer 24 hour emergency plumbing across Austin.")]


@pytest.mark.parametrize("reply,answered", [
    ('{"answer":"Yes","quote":"We offer 24 hour  emergency plumbing","page":1}', True),
    ('{"answer":"Yes","quote":"We are open all night for emergencies","page":1}', False),  # not on the page
    ('{"answer":"Yes","quote":"We","page":1}', False),
    ('{"answer":null}', False),
    ("Sure! They do.", False),
])
async def test_an_answer_needs_a_quote_that_is_really_on_the_website(monkeypatch, reply, answered):
    async def pages(_):
        return PAGES

    async def complete(prompt, system=None):
        assert system == rq.SYSTEM
        return {"ok": True, "text": reply}
    monkeypatch.setattr(rq, "_pages", pages)
    monkeypatch.setattr(llm_copy, "complete", complete)
    got = await rq.ask("https://a.com/", "Do they do emergencies?")
    assert got["answered"] is answered and (got["page"] == "https://a.com/") is answered
