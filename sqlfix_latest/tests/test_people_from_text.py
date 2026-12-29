"""Decision makers named in prose are found; business names, navigation text and lone surnames are not."""
import pytest

from app.integrations.prod.enricher import _pick_owner
from app.integrations.prod.field_extract import extract_all, people_from_cards, people_from_text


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


def _names(html_text, url="https://www.example-firm.com/"):
    return [p["name"] for p in extract_all(html_text, url)["people"]]


@pytest.mark.parametrize("page,url", [
    ("<div>Tampa Magazine</div><div>and a 2026 Dentist of the Year by</div>", "https://a.com/"),
    ("<div>Indian Land</div><div>Family Dentist</div>", "https://a.com/"),
    ("<div>Principal</div><div>Happy People</div>", "https://a.com/"),
    ("<div>Environmental Liability</div><div>Directors</div>", "https://a.com/"),
    ("<p>Meet Dr. Heddaya Wesley Chapel and North Tampa</p>", "https://a.com/"),
    ("<p>President-Elect Matthew W. Howell, Alston</p>", "https://a.com/"),
    ("<div>Fields Howell</div><div>Attorneys</div>", "https://www.fieldshowell.com/"),
])
def test_places_slogans_and_firm_names_are_not_people(page, url):
    assert _names(page, url) == []


@pytest.mark.parametrize("page,full", [
    ("<p>Sarah Barr McAuley, DMD</p><p>Dr. Barr McAuley enjoys her work. Meet Dr. Barr McAuley</p>", "Sarah Barr McAuley"),
    ("<p>Margaret Smart Booz, Principal</p>", "Margaret Smart Booz"),
    ("<p>Meet Dr. Ana Marai Vales</p>", "Ana Marai Vales"),
    ("<p>Meet Dr. John Smith Today</p>", "John Smith"),
])
def test_three_part_names_are_not_cut_short(page, full):
    assert _pick_owner(extract_all(page, "https://a.com/")["people"]) == full


def _mails(page, url):
    return [e["value"] for e in extract_all(page, url)["emails"]]


def test_a_firms_shorter_second_domain_counts_but_an_agency_footer_does_not():
    assert _mails("<p>Email kim@kklinelaw.com</p><p>Site by hi@pixelagency.com</p>", "https://www.kimklinelaw.com/") == ["kim@kklinelaw.com"]


def test_template_and_booking_platform_contacts_are_not_the_business():
    assert _mails("<p>info@mysite.com</p>", "https://a.com/") == []
    out = extract_all('<p>"Great tool" - Janine Jarman, Owner, Hairroin Salon</p><a href="mailto:sales@blvd.co">s</a><a href="mailto:lavish@gmail.com">e</a>',
                      "https://www.joinblvd.com/b/lavish/widget")
    assert [e["value"] for e in out["emails"]] == ["lavish@gmail.com"] and out["people"] == []


def test_sentence_words_never_become_part_of_a_name():
    assert _names("<p>Meet Dr. Ulises A. Guzman Orthodontist</p>", "https://a.com/") == ["Ulises A. Guzman"]
    assert _names("<p>led by Know Sami Sreis, DMD</p><p>Button Jeannette Barrueta, MD Dr. Barrueta</p>", "https://a.com/") == ["Sami Sreis", "Jeannette Barrueta"]
    assert _names("<div>Tampa Style Magazine</div><div>Director</div>", "https://a.com/") == []


def test_titles_and_form_words_are_not_owner_names():
    assert _names("<div>Chief Executive Officer</div><div>Owner</div><div>Select One</div><div>Doctor</div>", "https://a.com/") == []
    assert sorted(_names("<p>Meet Dr. Kevin Delles Comprehensive</p><p>led by Help Alyssa Berman, DVM</p><p>Chuck Harbaugh President, Owner</p>", "https://a.com/")) == ["Alyssa Berman", "Chuck Harbaugh", "Kevin Delles"]


@pytest.mark.parametrize("name,title", [
    ("Claire Thornton", "Managing Partner, Thornton & Associates Solicitors"), ("Daniel Brooks", "Founder, Kitchenware Brand"),
    ("Ibrahim Caliskan", "Owner, Kitchen Cabinet Design — Orland Park, IL"), ("Ibrahim Buainain", "President and CEO , Aramco Trading Company"),
    ("Rob Neville", "President and CEO, Goodwill Central Texas"), ("Helen Ball", "Partner and Specialist Pensions Lawyer at Sackers"),
    ("Programme Head", "CEO"), ("Did You Hear", "Vendor or Partner"), ("Bicoastal Properties", "President")])
def test_a_quoted_customer_or_a_phrase_is_not_taken_for_this_business(name, title):
    assert people_from_cards([name, title], "www.brightagency.com") == []


@pytest.mark.parametrize("title", ["Founder & CEO", "Vice President / Owner", "President, Central and Southern Regions", "Managing Director, India",
                                   "Owner, Bright Agency", "Partner & Chief Brand Officer", "Founder at Bright Agency", "CEO and Founder"])
def test_the_business_own_people_are_still_named(title):
    assert [p["name"] for p in people_from_cards(["Mike Morgan", title], "www.brightagency.com")] == ["Mike Morgan"]


def test_a_customer_quote_in_prose_is_not_taken_for_this_business():
    assert people_from_text("Daniel Brooks, Founder, Kitchenware Brand", "www.brightagency.com") == []
    assert [p["name"] for p in people_from_text("Tom Reed, Owner, serving Austin since 1998.", "www.reedplumbing.com")] == ["Tom Reed"]
