"""Saving a business again: branches stay apart, a closed one stays closed, nothing known is lost."""
import asyncio

from conftest import FakeSupabase

from app.layers import persistence_layer as store


def _save(monkeypatch, *leads, fake=None):
    fake = fake or FakeSupabase()
    monkeypatch.setattr(store, "get_supabase", lambda: fake)
    asyncio.run(store.upsert_global_batch([dict(x) for x in leads]))
    return fake


def _lead(fp, name, city="Pune", **extra):
    return {"fingerprint": fp, "name": name, "city": city, "state": "MH", "source": "osm", **extra}


def test_branches_with_one_phone_or_website_stay_separate(monkeypatch):
    fake = _save(monkeypatch,
                 _lead("a", "Cult Gym Baner", phone_normalized="911111111111", website_domain="cult.fit", google_place_id="p1"),
                 _lead("b", "Cult Gym Wakad", phone_normalized="911111111111", website_domain="cult.fit", google_place_id="p2"),
                 _lead("c", "Cult Gym", city="Mumbai", website_domain="cult.fit"))
    rows = fake.rows("leads_global")
    assert len(rows) == 3
    assert [r.get("phone_normalized") for r in rows].count("911111111111") == 1


def test_saving_again_fills_gaps_and_keeps_closed_and_sources(monkeypatch):
    fake = _save(monkeypatch, _lead("a", "Asha Salon", phone_normalized="912222222222", business_status="PERMANENTLY_CLOSED"))
    _save(monkeypatch, _lead("z", "Asha Salon & Spa", phone_normalized="912222222222", source="maps_serper",
                             website="https://asha.example", business_status="OPERATIONAL"), fake=fake)
    (row,) = fake.rows("leads_global")
    assert row["name"] == "Asha Salon" and row["website"] == "https://asha.example"
    assert row["business_status"] == "CLOSED"
    assert set(row["source_provenance"]) == {"osm", "maps_serper"}


def test_social_page_is_not_a_shared_website(monkeypatch):
    fake = _save(monkeypatch, _lead("a", "Asha Salon", website_domain="facebook.com"), _lead("b", "Ravi Salon", website_domain="facebook.com"))
    assert len(fake.rows("leads_global")) == 2


def test_saved_lead_keeps_its_country():
    from app.layers.persistence_layer import _with_country
    assert _with_country({"phone_e164": "+919876543210"})["country"] == "IN"
    assert _with_country({"phone_e164": "+12122000001", "raw_data": {"country": "CA"}})["country"] == "CA"
    assert "country" not in _with_country({"phone_normalized": "2122000001"})
