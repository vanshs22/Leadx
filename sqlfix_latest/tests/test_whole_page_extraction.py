"""Everything a readable page says is captured, and nothing it does not say. Each case was seen on a real website."""
import asyncio

import pytest

from app.integrations.prod import enricher
from app.integrations.prod.enricher import _merge_parsed, _parse_content, _pick_owner
from app.integrations.prod.field_extract import extract_all

SITE = "https://brittanlaw.com"
PAD = "<div class='header-junk'></div>" * 800  # about 24,000 characters of markup before the content


def _serve(monkeypatch, pages):
    asked = []

    async def fetch(url, timeout=20, light=False):
        asked.append(url)
        html = pages.get(url) or pages.get(url.rstrip("/") + "/") or pages.get(url.rstrip("/"))
        return {"ok": bool(html), "html": html or "", "text": "", "method": "test"}
    monkeypatch.setattr(enricher, "fetch_scrapling", fetch)
    return asked


async def _crawl(monkeypatch, pages, home):
    asked, stats = _serve(monkeypatch, pages), {}
    await enricher._fetch_secondary_pages(SITE, home, stats=stats)
    merged = _parse_content(home, SITE)
    for _, page in stats["parsed"]:
        merged = _merge_parsed(merged, page)
    return merged, asked


@pytest.mark.parametrize("hidden", [
    "<style>/* Font by Ana Type, anatype@gmail.com */ @font-face{font-family:x}</style>",
    "<!-- theme by anatype@gmail.com -->",
    "<script>var font={designer:'anatype@gmail.com'}</script>",
])
def test_address_in_styling_code_scripts_or_comments_is_not_a_contact(hidden):
    assert extract_all(f"<html><head>{hidden}</head><body>Call us</body></html>", SITE)["emails"] == []


def test_own_domain_address_in_page_data_is_still_found():
    out = extract_all("<script>window.data={mail:'office@brittanlaw.com'}</script>", SITE)
    assert [e["value"] for e in out["emails"]] == ["office@brittanlaw.com"]


@pytest.mark.parametrize("address", ["youremail@gmail.com", "your.name@gmail.com", "john.doe@gmail.com", "name@gmail.com"])
def test_form_placeholder_is_not_a_contact(address):
    assert extract_all(f'<a href="mailto:{address}">x</a><p>{address}</p>', SITE)["emails"] == []


async def test_email_after_the_first_12000_characters_is_found(monkeypatch):
    home = '<a href="/contact/">Contact</a>'
    got, _ = await _crawl(monkeypatch, {SITE + "/contact/": PAD + "<p>office@brittanlaw.com</p>"}, home)
    assert "office@brittanlaw.com" in got["emails"]


async def test_team_page_leads_to_profile_pages(monkeypatch):
    home = '<a href="/our-team/">Team</a>'
    pages = {SITE + "/our-team/": '<a href="/bill-brittan/">Bill Brittan</a><a href="/personal-injury/">Personal Injury</a>',
             SITE + "/bill-brittan/": "<h1>Bill Brittan</h1><p>Founding Partner</p><p>bbrittan@brittanlaw.com</p>"}
    got, asked = await _crawl(monkeypatch, pages, home)
    assert "bbrittan@brittanlaw.com" in got["emails"]
    assert SITE + "/personal-injury/" not in asked
    bill = next(p for p in got["people"] if p["name"] == "Bill Brittan")
    assert (bill["page"], bill["email"]) == (SITE + "/bill-brittan/", "bbrittan@brittanlaw.com")


async def test_contact_page_is_chosen_by_its_link_text(monkeypatch):
    home = '<a href="/p/77"><span>Contact us</span></a><a href="/p/78">Gallery</a>'
    got, asked = await _crawl(monkeypatch, {SITE + "/p/77": "<p>office@brittanlaw.com</p>"}, home)
    assert got["emails"] == ["office@brittanlaw.com"] and SITE + "/p/78" not in asked


async def test_profile_links_blocked_by_robots_are_left_alone(monkeypatch):
    pages = {SITE + "/robots.txt": "User-agent: *\nDisallow: /bill-brittan", SITE + "/our-team/": '<a href="/bill-brittan/">Bill Brittan</a>'}
    _, asked = await _crawl(monkeypatch, pages, '<a href="/our-team/">Team</a>')
    assert SITE + "/bill-brittan/" not in asked


def test_people_and_facts_from_inner_pages_survive_the_merge():
    home = _parse_content("<p>Welcome</p>", SITE)
    about = _parse_content("<p>Founded by Dr. Sarah Lee.</p><p>office@brittanlaw.com</p>"
                           '<script type="application/ld+json">{"@type":"Dentist","name":"Lee","openingHours":"Mo-Fr 09:00-17:00"}</script>', SITE + "/about")
    got = _merge_parsed(home, about)
    assert got["owner_name"] == "Sarah Lee"
    assert got["people"][0]["page"] == SITE + "/about"
    assert got["business_jsonld"]["hours"] == "Mo-Fr 09:00-17:00"
    assert got["field_evidence"]["emails"][0]["page"] == SITE + "/about"


def test_a_founder_on_an_inner_page_beats_a_dentist_on_the_homepage():
    got = _merge_parsed(_parse_content("<p>Amy Park, Dentist</p>", SITE), _parse_content("<p>Founded by Dr. Sarah Lee.</p>", SITE + "/about"))
    assert got["owner_name"] == "Sarah Lee"


@pytest.mark.parametrize("html", [
    "<p>Owned and operated by Gallatin Co</p>", "<p>Las Vegas, Director</p>", "<p>Founded by San Antonio</p>",
    "<p>Orange County - Owner</p>", "<h3>Las Vegas</h3><p>Managing Partner</p>", "<li>Glen Burnie, MD</li><li>Glendale, AZ</li>",
    "<h2>Who We Are</h2><p>Your Food Truck's Tech Partner</p>", "<li>United Healthcare</li><li>Principal</li>", "<a>Special Needs Forms</a><a>Doctor Referrals</a>",
    "<p>“Great firm” — Dr. Amite Dominick, Founder of the Texas Prisons Community Advocates</p>", "<b>Patricio Tarantino</b><i>Founder of</i><i>MixAula</i>",
])
def test_places_and_companies_are_not_owners(html):
    assert _parse_content(html, SITE)["owner_name"] is None


@pytest.mark.parametrize("html,name", [
    ("<h2>Meet Dr. James Ortiz</h2>", "James Ortiz"), ("<p>Led by Dana Cole</p>", "Dana Cole"),
    ("<h3>Dana Cole</h3><p>Owner &amp; Master Plumber</p>", "Dana Cole"), ("<p>Our office is led by Luis Cortés, a partner</p>", "Luis Cortés"),
    ("<p>Dr. David Yu, DDS, MS | Dr. Nicole Lee, DDS</p>", "David Yu"), ("<p>Dana Cole, Founder of Brittan Law</p>", "Dana Cole"),
    ("<p>Sarah Lee, MD</p><p>Book with Dr. Lee today</p>", "Sarah Lee"), ("<p>Pat Roe, Director</p><h3>Jo Brittan</h3><p>Attorney</p>", "Jo Brittan"),
])
def test_owner_named_in_a_sentence_or_team_card(html, name):
    assert _parse_content(html, SITE)["owner_name"] == name


def test_a_name_without_an_owner_title_stays_a_person_only():
    assert _pick_owner([{"name": "Blog Writer", "title": None, "source": "jsonld"}, {"name": "Pat Roe", "title": "Office Manager", "source": "text"},
                        {"name": "Al Vice", "title": "Vice President", "source": "text"}]) is None


@pytest.mark.parametrize("found,kept", [("ana@type-foundry.com", "listing@acmeroofing.com"), ("info@acmeroofing.com", "info@acmeroofing.com"),
                                         ("acmeroofingtx@gmail.com", "acmeroofingtx@gmail.com")])
async def test_only_the_companys_own_address_replaces_the_listed_one(monkeypatch, found, kept):
    from app.layers import enrichment_layer as layer

    async def free(lead, **_):
        return {"patch": {}, "audit": {}}

    async def deep(leads, **_):
        return [{**leads[0], "email": found, "email_valid": True, "enrichment_ok": True}]
    monkeypatch.setenv("LEADX_LOCAL_VALIDATION", "0")
    monkeypatch.setattr(layer, "enrich_intelligent", free)
    monkeypatch.setattr(layer, "enrich_batch", deep)
    lead = {"id": "l1", "name": "Acme Roofing", "website": "https://acmeroofing.com", "website_domain": "acmeroofing.com", "email": "listing@acmeroofing.com"}
    row = (await layer.enrich([lead]))[0]
    assert row["email"] == kept


async def test_every_empty_field_has_a_reason(monkeypatch):
    pages = {SITE: '<a href="/contact/">Contact</a><a href="/about/">About</a><p>made by hello@webagency.com</p>', SITE + "/contact/": "<p>Call 512-555-0100</p>"}
    _serve(monkeypatch, pages)
    monkeypatch.setenv("LEADX_ALT_RECOVERY", "0")
    monkeypatch.setenv("ENRICH_SEARCH_FALLBACK", "0")
    raw = (await enricher.enrich_one(SITE, use_crawl4ai=False, use_firecrawl=False, company_name="Brittan Law"))["raw_extraction"]
    assert raw["gaps"]["email"] == "rejected_as_wrong"
    assert raw["gaps"]["owner_name"] == "page_failed"
    assert raw["crawl"]["failed"] == [SITE + "/about/"]


def test_only_real_phone_numbers_are_kept_and_none_are_crowded_out():
    page = ('<svg><path d="M4.6-1.9.4-.2.7-.3.9-.3"/></svg><style>u{unicode-range:U+0102-0103}</style><time datetime="2026-12-23 03">x</time>'
            '<div data-pos="35.276 35.851"></div><p>A 267.214.7755</p><p>B 267.409.7804</p><p>C 332.230.5545</p><p>Boston, MA 02108<br>617-477-0543</p>')
    assert sorted(_parse_content(page, "https://a.com/")["phones"]) == ["+12672147755", "+12674097804", "+13322305545", "+16174770543"]


def _pdf(text):
    stream = f"BT /F1 12 Tf 20 700 Td ({text}) Tj ET".encode()
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 5 0 R>>>>/Contents 4 0 R>>",
            b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream), b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    return b"%PDF-1.4\n" + b"".join(b"%d 0 obj%sendobj\n" % (i, o) for i, o in enumerate(objs, 1)) + b"trailer<</Root 1 0 R>>\nstartxref\n0\n%%EOF"


async def test_contacts_only_in_a_pdf_are_found_on_the_same_site_only(monkeypatch):
    from app.integrations.prod import net_safety
    got = []

    async def get(url, **_):
        got.append(url)
        return type("R", (), {"status_code": 200, "content": _pdf("Email office@brittanlaw.com or call 617-477-0543")})(), None
    monkeypatch.setattr(net_safety, "safe_get", get)
    home = '<a href="/price-list.pdf">Prices</a><a href="https://elsewhere.com/x.pdf">Other</a>'
    merged, _ = await _crawl(monkeypatch, {}, home)
    assert got == [SITE + "/price-list.pdf"]
    assert merged["email"] == "office@brittanlaw.com" and merged["phones"] == ["+16174770543"]
