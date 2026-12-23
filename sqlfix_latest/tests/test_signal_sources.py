"""Tools, permit and news signals carry a source and a date; namesakes and other addresses are not attached."""
from datetime import datetime, timezone

import httpx
import pytest

from app.integrations.prod import buying_signals as b


def test_tools_are_read_from_the_companys_pages():
    found = b.hiring_from_html('<script src="https://assets.calendly.com/w.js"></script><link href="/wp-content/x.css">')
    assert found["tools"] == ["Calendly", "WordPress"] and found["seen_at"]


@pytest.mark.asyncio
async def test_permit_and_news_signals(monkeypatch):
    now = datetime.now(timezone.utc)
    b._cache.clear()
    monkeypatch.setattr(b, "_NEWS_GAP", 0)

    def handler(request):
        if "cityofchicago" in request.url.host:
            assert "street_number='809'" in request.url.params["$where"] and "RANDOLPH" in request.url.params["$where"]
            return httpx.Response(200, json=[{"issue_date": now.strftime("%Y-%m-%dT00:00:00.000")}])
        return httpx.Response(200, json={"articles": [{"title": "Another Goat opens", "seendate": "x"},
                                                      {"title": "Girl & The Goat expands", "seendate": now.strftime("%Y%m%dT000000Z"), "url": "https://n.test/a"}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        permit = await b._permit(c, "809 W Randolph St", "Chicago")
        news = await b._news(c, "Girl & the Goat", "Chicago")
        assert await b._news(c, "Goat", "Chicago") is None and await b._permit(c, "809 W Randolph St", "Austin") is None
    signals = {s["signal_type"]: s for s in b.build_signals([permit, news])}
    assert signals["permit_or_expansion"]["source"] == "city_permit_record" and signals["permit_or_expansion"]["evidence"]["source_url"]
    assert "Girl & The Goat expands" in signals["news_mention"]["text"]


@pytest.mark.parametrize("html", [
    "<h3>Give Kids</h3><p>Dentist</p>", "<p>Crooked Teeth</p><p>Fear of the Dentist</p>",
    "<p>Our clients say it best. Erica Lugo, Owner | EricaFitLove.com</p>",
    "<p>The firm was founded by Lewis Gunckel in 1853.</p>"])
def test_names_that_are_not_the_owner_are_left_out(html):
    from app.integrations.prod.field_extract import extract_all
    assert extract_all(html, "https://acmelaw.com")["people"] == []


def test_a_job_word_stuck_to_a_name_is_removed():
    from app.integrations.prod.field_extract import extract_all
    people = extract_all("<p>President: Bartholomew Freeze Vice President: Bryan Mahoney</p>", "https://acmelaw.com")["people"]
    assert [p["name"] for p in people if "Vice" in p["name"]] == [] and any(p["name"] == "Bartholomew Freeze" for p in people)


@pytest.mark.parametrize("html", [
    "<h4>Henry Schein</h4><p>DENTAL SOLUTIONS PARTNER</p>",
    "<p>Board President: Corrin Hatala President-Elect: Ryan Sheahan</p>"])
def test_vendor_partners_and_glued_titles_are_not_owners(html):
    from app.integrations.prod.field_extract import extract_all
    assert not [p["name"] for p in extract_all(html, "https://acmelaw.com")["people"] if "Schein" in p["name"] or "Elect" in p["name"]]


@pytest.mark.parametrize("html", [
    "<h4>Pay Online</h4><p>Doctors &amp; Staff</p>",
    "<h4>National Reputation Individual</h4><p>Partner</p>",
    "<h4>Joseph Cordell Co-Founder</h4><p>Principal</p>",
    "<h4>Jennifer Captain</h4><p>Director of Operations</p>"])
def test_slogans_glued_titles_and_department_heads_are_not_owners(html):
    from app.integrations.prod.enricher import _pick_owner
    from app.integrations.prod.field_extract import extract_all
    owner = _pick_owner(extract_all(html, "https://acmelaw.com")["people"], "Acme Law")
    assert owner is None or owner == "Joseph Cordell"


def test_no_owner_is_guessed_from_a_long_list_of_doctors():
    from app.integrations.prod.enricher import _pick_owner
    chain = [{"name": n, "title": "General Dentist"} for n in ("Hung Luong", "Juan Cabrera", "Amy Park")]
    assert _pick_owner(chain, "Dentalworks") is None
    assert _pick_owner(chain[:2], "Dentalworks") == "Hung Luong"
    assert _pick_owner(chain + [{"name": "Sam Glick", "title": "Owner"}], "Dentalworks") == "Sam Glick"


@pytest.mark.parametrize("name", ["Vilija Hudson With", "Washburn University School", "Forefront Chiropractic", "Adam Award-Winning"])
def test_page_words_are_not_a_persons_name(name):
    from app.integrations.prod.field_extract import extract_all
    html = f"<h4>{name}</h4><p>Founder</p>"
    assert name not in [p["name"] for p in extract_all(html, "https://acmelaw.com")["people"]]
