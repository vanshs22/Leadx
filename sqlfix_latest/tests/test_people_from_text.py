"""Decision makers named in prose are found; business names, navigation text and lone surnames are not."""
import pytest

from app.integrations.prod.enricher import _pick_owner
from app.integrations.prod.field_extract import extract_all, people_from_text


@pytest.mark.parametrize("html,expected", [
    ("<p>Lee Family Dental was founded by Dr. Sarah Lee in 2009.</p>", ["Sarah Lee"]),
    ("<p>Family owned and operated by Mike Cole and Dana Cole since 1998.</p>", ["Mike Cole", "Dana Cole"]),
    ("<h2>Meet Dr. James Ortiz</h2>", ["James Ortiz"]),
    ("<p>Tom Reed - Owner</p>", ["Tom Reed"]),
    ("<p>Owner: Tom Reed</p>", ["Tom Reed"]),
    ("<h3>Sarah Lee, DDS</h3>", ["Sarah Lee"]),
])
def test_finds_the_decision_maker(html, expected):
    names = [p["name"] for p in extract_all(html, "https://x.com/about")["people"]]
    assert names == expected


@pytest.mark.parametrize("html", [
    "<p>Founded by Austin Family Dental Group in 2001.</p>",
    "<p>Owned and operated by Cole Plumbing Services.</p>",
    "<p>Meet Our Team</p><p>Contact Us - Owner</p>",
    "<p>Meet Dr. Ortiz</p>",                     # surname only: nothing to personalise on
    "<footer>(c) 2025 Cole Plumbing LLC. All rights reserved.</footer>",
])
def test_rejects_business_names_navigation_and_lone_surnames(html):
    assert extract_all(html, "https://x.com/about")["people"] == []


def test_every_text_hit_is_marked_as_text_sourced():
    assert all(p["source"] == "text" for p in people_from_text("Founded by Dr. Sarah Lee."))


def test_pick_owner_needs_an_owner_title():
    people = [{"name": "Text Person", "title": None, "source": "text"}, {"name": "Ld Person", "title": None, "source": "jsonld"},
              {"name": "Titled Owner", "title": "Owner", "source": "text"}]
    assert _pick_owner(people) == "Titled Owner"
    assert _pick_owner(people[:2]) is None  # a page author without a title was being delivered as the owner
    assert _pick_owner([]) is None


@pytest.mark.parametrize("name,ok", [
    ("Sarah Lee", True), ("Mary-Ann O'Neil", True), ("Dana K. Cole", True), ("James Ortiz", True),
    ("admin", False), ("Administrator", False), ("webmaster", False), ("Site Admin", False), ("John", False),
    ("enternettests2", False), ("jsmith", False), ("info@acme.com", False), ("Acme Plumbing Services", False),
])
def test_is_plausible_person(name, ok):
    from app.integrations.prod.field_extract import is_plausible_person
    assert is_plausible_person(name) is ok


def test_wordpress_admin_author_in_json_ld_is_not_an_owner():
    html = '<script type="application/ld+json">{"@graph":[{"@type":"Person","name":"admin"}]}</script>'
    assert extract_all(html, "https://x.com/")["people"] == []


def test_business_name_with_credential_letters_is_not_a_person():
    # real false positive: the heading "Why Memphis Trusts Arbor MD" produced the owner "Trusts Arbor"
    html = "<h2>Why Memphis Trusts Arbor MD</h2><p>We are certified arborists.</p>"
    assert extract_all(html, "https://x.com/")["people"] == []
