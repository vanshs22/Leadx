"""Every paged source is read to its end, and a read cut off part-way goes on from the page it reached."""
import asyncio

from app.integrations.prod import city_records, directory_discovery as dd, routes, web_search as ws
from tests.test_removal_and_search_claims import db  # noqa: F401  (the fake database)


def _engine(monkeypatch, pages: int, refused: set = frozenset()):
    """A search server with ``pages`` pages of two results each; a refused page answers with no engines."""
    asked = []

    class R:
        def __init__(self, q, n):
            self.q, self.n = q, n

        def raise_for_status(self):
            pass

        def json(self):
            if self.n in refused:
                return {"results": [], "unresponsive_engines": [["google", "captcha"]]}
            if self.n > pages:
                return {"results": []}
            return {"results": [{"url": f"https://x.com/{abs(hash(self.q))}/{self.n}/{i}", "title": "t"} for i in range(2)]}

    class C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def get(self, url, params):
            asked.append((params["q"], params["pageno"]))
            return R(params["q"], params["pageno"])

    monkeypatch.setenv("SEARXNG_URL", "http://searx.test")
    monkeypatch.setattr(ws.httpx, "AsyncClient", C)
    return asked


def test_a_search_reads_past_the_first_three_pages(monkeypatch):
    monkeypatch.delenv("LEADX_SEARCH_MAX_PAGES", raising=False)
    _engine(monkeypatch, 8)
    got = asyncio.run(ws.searxng_search("dentist austin"))
    assert len(got) == 16 and got.next_page is None


def _one_lane(monkeypatch):
    async def nothing(*_, **__):
        return []

    async def no_places(*_, **__):
        return [], []

    monkeypatch.setattr(routes, "lanes_by_search", lambda: {("yelp.com", "site:{domain} {industry} {location}"): ["yelp"]})
    monkeypatch.setattr(routes, "_SWEEP", ())
    monkeypatch.setattr(routes, "_read_lists", nothing)
    monkeypatch.setattr(routes, "_find_websites", nothing)
    monkeypatch.setattr(routes, "save_to_bank", nothing)
    monkeypatch.setattr("app.integrations.prod.open_data.sub_places", no_places)
    monkeypatch.setenv("LEADX_SEARCH_PAID_FALLBACK", "0")


def _run():
    return asyncio.run(routes.search_lanes("dentist", "US", "TX", "Austin"))[1]


def test_a_long_search_goes_on_from_the_page_it_reached(db, monkeypatch):  # noqa: F811
    _one_lane(monkeypatch)
    asked = _engine(monkeypatch, 12)
    assert _run() is True
    row = db["global_discovery_coverage"][0]
    assert row["page_reached"] == 5 and not row["exhausted"]
    while _run():
        pass
    assert [n for _, n in asked] == list(range(1, 14))  # every page once, and the empty one that ends it
    assert row["exhausted"] and not _run() and len(asked) == 13


def test_a_refused_page_is_not_the_end(db, monkeypatch):  # noqa: F811
    _one_lane(monkeypatch)
    _engine(monkeypatch, 12, refused={3})
    assert _run() is True
    row = db["global_discovery_coverage"][0]
    assert row["page_reached"] == 2 and not row["exhausted"]
    assert _run() is False  # still refused: nothing gained, so the job stops asking for now
    assert not row["exhausted"]
    asked = _engine(monkeypatch, 4)
    while _run():
        pass
    assert asked[0][1] == 3 and row["exhausted"]


def test_an_old_finished_search_starts_again_at_page_one(db, monkeypatch):  # noqa: F811
    _one_lane(monkeypatch)
    _engine(monkeypatch, 2)
    _run()
    db["global_discovery_coverage"][0]["last_run_at"] = "2020-01-01T00:00:00+00:00"
    asked = _engine(monkeypatch, 2)
    _run()
    assert asked[0][1] == 1


def test_a_licence_register_is_read_to_the_last_row(monkeypatch):
    offsets = []

    class R:
        def __init__(self, rows):
            self.rows = rows

        def raise_for_status(self):
            pass

        def json(self):
            return self.rows

    class C:
        async def get(self, url, params):
            offsets.append(int(params.get("$offset", 0)))
            left = max(0, 4500 - offsets[-1])
            return R([{"n": i} for i in range(min(left, int(params["$limit"])))])

    rows = asyncio.run(city_records._get(C(), "data.example", "abcd", limit="50000"))
    assert len(rows) == 4500 and offsets == [0, 2000, 4000]


def test_each_listing_is_walked_to_its_end_even_when_another_had_the_same_names(monkeypatch):
    from tests.test_free_discovery import _page, _pages
    _pages(monkeypatch, {"https://dir.example/a": _page(["A"]), "https://dir.example/b": _page(["A"], "/b?p=2"),
                         "https://dir.example/b?p=2": _page(["B"])})

    async def none(*_):
        return []

    async def keep(recs):
        pass

    monkeypatch.setattr(dd, "seeds", lambda *_: ["https://dir.example/a", "https://dir.example/b"])
    monkeypatch.setattr(dd, "searched_seeds", none)
    monkeypatch.setattr(dd, "fill_websites", keep)
    names = {r["name"] for r in asyncio.run(dd.discover_directories("dentist", "Austin, TX"))}
    assert names == {"A Dental", "B Dental"}


def test_a_read_cut_off_by_time_is_not_marked_done(monkeypatch):
    recorded = []

    async def record(industry, source, *a, **k):
        recorded.append(source)

    async def cut(industry, location, only=(), stats=None, budget_seconds=None):
        stats.update({name: {"rows": 3, "timed_out": True} for name in only})
        return []

    async def nothing(*_, **__):
        return []

    monkeypatch.setattr(routes, "_done_searches", lambda *_: set())
    monkeypatch.setattr(routes, "_record_global_coverage", record)
    monkeypatch.setattr(routes, "save_to_bank", nothing)
    monkeypatch.setattr("app.integrations.prod.free_discovery.discover_free", cut)
    asyncio.run(routes.free_routes("dentist", "US", "TX", "Austin", only=("directories",)))
    assert recorded == []
