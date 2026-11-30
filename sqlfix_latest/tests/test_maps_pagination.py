from __future__ import annotations

import pytest

from app.integrations.prod import multi_source_discovery as msd


def _place(i: int) -> dict:
    return {"title": f"Biz {i}", "address": f"{i} Main St, Austin, TX", "phoneNumber": f"512555{i:04d}", "website": f"https://biz{i}.example.com"}


def _fake_maps(total: int, per_page: int = 10, calls: list | None = None):
    async def fake(query, location, num=20, page=1):
        if calls is not None:
            calls.append((query, page))
        lo = (page - 1) * per_page
        return [_place(i) for i in range(lo, min(total, lo + per_page))]
    return fake


@pytest.mark.asyncio
async def test_maps_pages_to_the_end_of_results(monkeypatch):
    calls: list = []
    monkeypatch.setattr(msd, "_serper_maps", _fake_maps(47, calls=calls))
    out = await msd.source_maps("plumber", "Austin, TX", ["plumber"], budget=1000)
    assert len(out) == 47                       # every page, not just the first
    assert max(p for _, p in calls) <= 8        # page 5 had 7 rows and page 6 was empty; at most one extra window is read


@pytest.mark.asyncio
async def test_maps_stops_at_budget(monkeypatch):
    calls: list = []
    monkeypatch.setattr(msd, "_serper_maps", _fake_maps(500, calls=calls))
    out = await msd.source_maps("plumber", "Austin, TX", ["plumber"], budget=30)
    assert 30 <= len(out) <= 40 and len(calls) <= 4


@pytest.mark.asyncio
async def test_run_cursor_resumes_next_round_and_marks_finished(monkeypatch):
    calls: list = []
    monkeypatch.setattr(msd, "_serper_maps", _fake_maps(45, calls=calls))
    msd.start_run_cursor()
    first = await msd.source_maps("plumber", "Austin, TX", ["plumber"], budget=20)
    second = await msd.source_maps("plumber", "Austin, TX", ["plumber"], budget=1000)
    names = {r["name"] for r in first} | {r["name"] for r in second}
    assert len(names) == 45 and not ({r["name"] for r in first} & {r["name"] for r in second})  # round 2 read new pages only
    calls.clear()
    assert await msd.source_maps("plumber", "Austin, TX", ["plumber"], budget=1000) == [] and calls == []  # finished query is not re-read


@pytest.mark.asyncio
async def test_maps_round_robins_queries_and_dedupes(monkeypatch):
    async def fake(query, location, num=20, page=1):
        return [_place(i) for i in range((page - 1) * 10, min(25, page * 10))]  # both queries return the same 25 places
    monkeypatch.setattr(msd, "_serper_maps", fake)
    out = await msd.source_maps("plumber", "Austin, TX", ["plumber", "plumbing company"], budget=1000)
    assert len(out) == 25


@pytest.mark.asyncio
async def test_sweep_walks_suburbs_after_the_city_runs_dry(monkeypatch):
    async def fake(query, location, num=20, page=1):
        base = {"Austin, TX": 0, "Round Rock, TX": 1000, "Cedar Park, TX": 2000}[location]
        return [_place(base + i) for i in range((page - 1) * 10, min(15, page * 10))]  # each area has 15 places
    async def areas(loc): return ["Round Rock, TX", "Cedar Park, TX"]
    async def no_zips(loc): return []
    monkeypatch.setattr(msd, "_serper_maps", fake)
    monkeypatch.setattr("app.integrations.prod.geo_subareas.sub_areas", areas)
    monkeypatch.setattr("app.integrations.prod.geo_subareas.zip_codes", no_zips)
    assert len(await msd.source_maps("plumber", "Austin, TX", ["plumber"], budget=1000)) == 45
    assert len(await msd.source_maps("plumber", "Austin, TX", ["plumber"], budget=20)) == 20  # still a hard cap


def test_subarea_names_are_ranked_and_exclude_the_home_town():
    from app.integrations.prod.geo_subareas import _rank_names
    els = [{"tags": {"name": "Austin", "place": "city"}}, {"tags": {"name": "Zilker", "place": "neighbourhood"}},
           {"tags": {"name": "Round Rock", "place": "city"}}, {"tags": {"name": "Pflugerville", "place": "town"}}, {"tags": {"place": "town"}}]
    assert _rank_names(els, "Austin, TX", 10) == ["Round Rock, TX", "Pflugerville, TX", "Zilker, TX"]


def test_industry_terms_expand_known_and_unknown_industries():
    from app.integrations.prod.industry_terms import terms
    assert "electrical contractor" in terms("Electricians") and terms("plumbing")[0] == "plumber"
    assert terms("florist") == ["florist", "florist company", "florist services", "florist near me"]
    assert terms("") == []


def test_overture_terms_are_exact_and_never_split_a_multiword_industry():
    from app.integrations.prod.open_data import taxonomy_terms
    assert taxonomy_terms("electrician") == ["electrician"]
    assert "landscaping" in taxonomy_terms("Lawn Care")            # known synonym maps to the real category
    assert taxonomy_terms("pet groomer") == ["pet_groomer"]        # unknown multi-word: no bare "groomer"/"pet" fragments
    assert "care" not in taxonomy_terms("elder care") and taxonomy_terms("florist") == ["florist"]


def test_self_hosted_firecrawl_joins_the_cascade_for_js_pages_only(monkeypatch):
    from app.integrations.prod import fetch_engine
    from app.integrations.prod.fetch_classify import Verdict
    engine = fetch_engine.Engine()
    monkeypatch.setattr(engine, "_available", lambda p: p == "firecrawl")  # browser/crawl4ai unavailable, so only Firecrawl is left
    monkeypatch.setenv("FIRECRAWL_API_URL", "http://firecrawl:3002")
    assert engine._next(Verdict("js_shell", "render", False), set(), "x.com") == "firecrawl"
    assert engine._next(Verdict("http_4xx", "http", False), set(), "x.com") is None     # refusals never escalate
    assert engine._next(Verdict("cloudflare", "challenge", False, 21600), set(), "x.com") is None  # challenges are never worked around
    monkeypatch.delenv("FIRECRAWL_API_URL")
    assert engine._next(Verdict("js_shell", "render", False), set(), "x.com") is None   # no self-hosted server: cloud stays last-resort only


@pytest.mark.asyncio
async def test_zip_sweep_runs_before_suburbs_and_keeps_the_city(monkeypatch):
    seen_locations: list[str] = []
    async def fake(query, location, num=20, page=1):
        seen_locations.append(location)
        base = {"Austin, TX": 0, "Austin, TX 78701": 1000, "Round Rock, TX": 2000}[location]
        return [_place(base + i) for i in range((page - 1) * 10, min(5, page * 10))]
    async def zips(loc): return ["Austin, TX 78701"]
    async def areas(loc): return ["Round Rock, TX"]
    monkeypatch.setattr(msd, "_serper_maps", fake)
    monkeypatch.setattr("app.integrations.prod.geo_subareas.zip_codes", zips)
    monkeypatch.setattr("app.integrations.prod.geo_subareas.sub_areas", areas)
    out = await msd.source_maps("plumber", "Austin, TX", ["plumber"], budget=1000)
    assert len(out) == 15 and seen_locations == ["Austin, TX", "Austin, TX 78701", "Round Rock, TX"]  # short page ends each area
    assert {r["city"] for r in out} == {"Austin", "Round Rock"}


@pytest.mark.asyncio
async def test_zip_codes_parses_and_formats(monkeypatch):
    from app.integrations.prod import geo_subareas
    monkeypatch.setenv("LEADX_ZIP_SWEEP", "1")
    geo_subareas._ZIP_CACHE["austin|TX"] = ["78701", "78702"]
    assert await geo_subareas.zip_codes("Austin, TX") == ["Austin, TX 78701", "Austin, TX 78702"]
    assert await geo_subareas.zip_codes("London") == [] and await geo_subareas.zip_codes("Austin, Texas") == []


def test_sample_pack_matches_the_industry_names_runs_store():
    from app.integrations.prod.sample_pack import category_patterns
    pats = category_patterns("roofing")
    assert any(p in "roofer" for p in pats) and any(p in "roofing contractor" for p in pats)
    assert any(p in "lawn care service" for p in category_patterns("landscaper"))
    assert all("," not in p and "(" not in p for p in category_patterns("a,b (c)"))  # safe inside a PostgREST or= filter
