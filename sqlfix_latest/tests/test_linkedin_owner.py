"""Owner and company details from LinkedIn pages as public search results show them. LinkedIn itself is never asked."""
import asyncio

import pytest

from app.integrations.prod import linkedin_lookup as li


def hit(title, snippet="", path="in/someone"):
    return {"title": title, "snippet": snippet, "link": f"https://www.linkedin.com/{path}?trk=x"}


@pytest.mark.parametrize("title,snippet,name,role", [
    ("Jane Doe - Owner - Glow Med Spa | LinkedIn", "", "Jane Doe", "Owner"),
    ("Jean-Paul Roux - Founder at Glow Med Spa LLC | LinkedIn", "", "Jean-Paul Roux", "Founder"),
    ("Jane Doe - Glow Med Spa | LinkedIn", "Austin, Texas · CEO of Glow Med Spa · Experience", "Jane Doe", "CEO"),
])
def test_an_owner_of_this_business_is_read(title, snippet, name, role):
    person = li._extract_people([hit(title, snippet)], "Glow Med Spa")[0]
    assert (person["name"], person["role"], person["owner"]) == (name, role, True)
    assert person["linkedin_url"] == "https://www.linkedin.com/in/someone"


@pytest.mark.parametrize("title,snippet", [
    ("Jane Doe - Owner - Shine Dental | LinkedIn", "Client of Glow Med Spa"),
    ("Jane Doe - Owner - Glow Med Spa Supplies | LinkedIn", ""),
    ("Jane Doe - Former Owner - Glow Med Spa | LinkedIn", ""),
    ("Jane Doe - Vice President - Glow Med Spa | LinkedIn", ""),
    ("Glow Med Spa - Owner - Glow Med Spa | LinkedIn", ""),
])
def test_someone_elses_owner_is_not_taken(title, snippet):
    assert li._extract_people([hit(title, snippet)], "Glow Med Spa") == []


def test_a_manager_is_a_contact_but_not_the_owner():
    person = li._extract_people([hit("Jane Doe - Practice Manager - Glow Med Spa | LinkedIn")], "Glow Med Spa")[0]
    assert person["owner"] is False


def test_the_owner_title_and_company_size_reach_the_lead(monkeypatch):
    async def search(query, num=5):
        if "linkedin.com/company" in query:
            return [hit("Other Firm | LinkedIn", path="company/other-firm"),
                    hit("Glow Med Spa | LinkedIn", "Glow Med Spa | 2-10 employees · Wellness", path="company/glow-med-spa")]
        return [hit("Jane Doe - Owner - Glow Med Spa | LinkedIn")]

    monkeypatch.setattr(li, "_search", search)
    lead = asyncio.run(li.enrich_lead_linkedin({"name": "Glow Med Spa Ltd", "city": "Austin"}))

    assert lead["owner_name"] == "Jane Doe"
    assert lead["social_links"]["linkedin"] == "https://www.linkedin.com/company/glow-med-spa"
    assert lead["raw_extraction"]["linkedin"]["employees"] == "2-10"
    assert lead["raw_extraction"]["people"] == [{"name": "Jane Doe", "title": "Owner", "source": "linkedin_search",
                                                 "linkedin_url": "https://www.linkedin.com/in/someone"}]


def test_a_bulk_order_lead_without_an_owner_is_looked_up(monkeypatch):
    from app.integrations.prod import deferred_enrichment as de
    from app.layers import enrichment_layer, persistence_layer
    saved = []

    async def enrich(rows, **kwargs):
        return [{**rows[0], "enrichment_ok": True}]

    async def find(lead):
        return {**lead, "owner_name": "Jane Doe"}

    async def save(batch):
        saved.extend(batch)

    monkeypatch.setattr(de, "_load", lambda *a: [{"id": "l1", "name": "Glow Med Spa"}])
    monkeypatch.setattr(enrichment_layer, "enrich", enrich)
    monkeypatch.setattr(li, "enrich_lead_linkedin", find)
    monkeypatch.setattr(persistence_layer, "upsert_enrichment_batch", save)
    from app.integrations.prod import waterfall_providers

    async def no_guess(*a):
        return None

    monkeypatch.setattr(waterfall_providers, "email_pattern_guess", no_guess)
    asyncio.run(de.run({"tenant_id": "t", "lead_ids": ["l1"]}))

    assert saved[0][1]["owner_name"] == "Jane Doe"
