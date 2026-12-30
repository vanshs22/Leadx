"""The proof promise: a proven lead is held 60 days, and a need that was not true is checked again and credited."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.crm import crm_api
from app.integrations.prod import credits, enricher, offers, qa, quality

PAGE = "<html><head>{head}</head><body>" + "<p>Family dental care in Austin.</p>" * 30 + "{body}</body></html>"
GOOD = PAGE.format(head='<title>Joe</title><meta name="description" content="x"><meta name="viewport" content="w">', body="")
BARE = PAGE.format(head='<meta name="viewport" content="w">', body="")

HEAD = '<title>Joe</title><meta name="description" content="x"><meta name="viewport" content="w">'
FORM = PAGE.format(head=HEAD, body='<form><input type="email"></form>')
BOOKING = PAGE.format(head=HEAD, body='<a href="https://calendly.com/joe">Book now</a>')


@pytest.mark.asyncio
@pytest.mark.parametrize("signals, html, wrong", [
    ([("missing_page_basics", {})], GOOD, True), ([("missing_page_basics", {})], BARE, False), ([("missing_page_basics", {})], None, None),
    ([("missing_page_basics", {})], "Access denied", None),
    ([("no_website", {})], GOOD, True), ([("no_website", {}), ("missing_page_basics", {})], BARE, False),
    ([("hiring", {})], GOOD, None), ([("missing_page_basics", {}), ("hiring", {})], GOOD, None),
    ([("slow_or_broken_site", {"detail": "slow load"})], GOOD, None), ([("slow_or_broken_site", {"detail": "not mobile friendly"})], GOOD, True),
    ([], GOOD, None),
    ([("ads_without_capture", {})], GOOD, None), ([("ads_without_capture", {})], FORM, True), ([("ads_without_capture", {})], BOOKING, True),
    ([("slow_or_broken_site", {})], GOOD, None), ([("slow_or_broken_site", {"detail": "", "source_url": "https://mobile.example"})], GOOD, None),
    ([("slow_or_broken_site", None)], GOOD, None),
])
async def test_the_need_is_read_from_the_website_again(fake_supabase, monkeypatch, signals, html, wrong):
    monkeypatch.setattr(qa, "get_supabase", lambda: fake_supabase)
    fake_supabase.store.update({"leads_global": [{"id": "l1", "name": "Joe", "city": "Austin", "website": "https://joe.example"}],
                                "lead_signals": [{"lead_id": "l1", "tenant_id": None, "signal_type": k, "evidence": e} for k, e in signals]})

    async def fetch(url, *a, **k): return {"ok": html is not None, "html": html}
    async def allowed(url): return True
    monkeypatch.setattr(enricher, "fetch_scrapling", fetch)
    monkeypatch.setattr(enricher, "home_allowed", allowed)
    assert await qa.need_is_wrong("t1", "l1") is wrong


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong, credited", [(True, True), (False, False), (None, False), (RuntimeError("site down"), False)])
async def test_only_a_need_that_we_found_wrong_is_credited(fake_supabase, monkeypatch, wrong, credited):
    tid, aid = uuid4(), uuid4()
    fake_supabase.store.update({"lead_assignments": [{"id": str(aid), "tenant_id": str(tid), "lead_id": "l1"}], "bad_lead_reports": []})
    monkeypatch.setattr(crm_api, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(qa, "get_supabase", lambda: fake_supabase)
    asked = []

    async def check(*_):
        if isinstance(wrong, Exception):
            raise wrong
        return wrong

    async def credit(*args, **more):
        asked.append(more)
        return {"ok": True, "credited": 1, "batch_credited": 0}
    monkeypatch.setattr(qa, "need_is_wrong", check)
    monkeypatch.setattr(credits, "credit_dead_contact", credit)
    out = await crm_api.report_bad_lead(tid, aid, crm_api.BadLeadReport(reason="need_not_true"))
    assert out["credit"]["applied"] is credited and asked == ([{"by_client": True}] if credited else [])
    assert fake_supabase.rows("bad_lead_reports")[0]["status"] == ("credited" if credited else "open")


@pytest.mark.asyncio
@pytest.mark.parametrize("credit, earlier, reads", [
    (None, None, 1), ("a", None, 0), (None, ("need_not_true", "open"), 0), (None, ("NEED_NOT_TRUE", "open"), 0),
    ("other", None, 1), (None, ("other", "open"), 1), (None, ("need_not_true", "rejected"), 1)])
async def test_the_website_is_read_once_for_a_need_report(fake_supabase, monkeypatch, credit, earlier, reads):
    tid, aid = uuid4(), uuid4()
    fake_supabase.store.update({
        "lead_assignments": [{"id": str(aid), "tenant_id": str(tid), "lead_id": "l1"}],
        "lead_credits": [{"id": "c1", "tenant_id": str(tid), "assignment_id": str(aid) if credit == "a" else credit}] if credit else [],
        "bad_lead_reports": [{"id": "0", "tenant_id": str(tid), "assignment_id": str(aid), "reason": earlier[0], "status": earlier[1]}] if earlier else []})
    monkeypatch.setattr(crm_api, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(qa, "get_supabase", lambda: fake_supabase)
    read = []

    async def check(*args): read.append(args)
    monkeypatch.setattr(qa, "need_is_wrong", check)
    out = await crm_api.report_bad_lead(tid, aid, crm_api.BadLeadReport(reason="need_not_true"))
    assert len(read) == reads and out["credit"]["already_credited"] is (credit == "a")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["proven", "verified"])
async def test_only_a_proven_lead_is_held_for_60_days(monkeypatch, kind):
    saved = {}

    class Query:
        def __init__(self, table): self.table = table
        def __getattr__(self, _): return lambda *a, **k: self

        def insert(self, row):
            if self.table == "lead_assignments":
                saved.update(row)
                raise RuntimeError("stop here")
            return self

        def execute(self): return type("R", (), {"data": []})()

    class Base:
        def table(self, name): return Query(name)

        def rpc(self, name, _params):
            q = Query(name)
            q.execute = lambda: type("R", (), {"data": True if name == "reserve_tenant_lead_slot" else None})()
            return q

    async def value(v): return v
    monkeypatch.setattr(quality, "get_supabase", lambda: Base())
    monkeypatch.setattr(offers, "required_needs", lambda *a: ("no_website",))
    monkeypatch.setattr(offers, "proven", lambda *a: True)
    monkeypatch.setattr(quality, "quota_remaining", lambda *a: value(5))
    monkeypatch.setattr(quality, "check_exclusivity_conflict", lambda *a, **k: value(False))
    monkeypatch.setattr(quality, "_assignment_kind", lambda *a: kind)
    await quality.assign_lead("l1", "t1", None, "dentist", [], offer_category="websites")
    assert saved["vertical"] == "dentist"
    if kind == "verified":
        assert "exclusive_until" not in saved
    else:
        left = datetime.fromisoformat(saved["exclusive_until"]) - datetime.now(timezone.utc)
        assert timedelta(days=59, hours=23) < left <= timedelta(days=60)


@pytest.mark.asyncio
async def test_the_daily_check_asks_again_for_the_whole_batch(fake_supabase, monkeypatch):
    now = datetime.now(timezone.utc).isoformat()
    fake_supabase.store.update({"lead_assignments": [], "lead_credits": [
        {"id": "1", "tenant_id": "t1", "assignment_id": "a1", "detail": {"source": "client_report"}, "created_at": now},
        {"id": "2", "tenant_id": "t1", "assignment_id": "a2", "detail": {"source": "batch"}, "created_at": now}]})
    asked = []

    def rpc(name, params):
        asked.append((name, params["p_assignment_id"]))
        return type("Q", (), {"execute": lambda self: type("R", (), {"data": 17})()})()
    monkeypatch.setattr(fake_supabase, "rpc", rpc, raising=False)
    monkeypatch.setattr(credits, "_sb", lambda: fake_supabase)
    assert (await credits.run_quality_guarantee_tick())["batch_credited"] == 17 and asked == [("leadx_credit_batch", "a1")]


@pytest.mark.asyncio
async def test_the_daily_check_takes_the_newest_first(monkeypatch):
    orders = {}

    class Query:
        def __init__(self, table): self.table = table
        def __getattr__(self, _): return lambda *a, **k: self

        def order(self, column, desc=False):
            orders.setdefault(self.table, []).append((column, desc))
            return self

        def execute(self): return type("R", (), {"data": []})()
    monkeypatch.setattr(credits, "_sb", lambda: type("Base", (), {"table": lambda self, name: Query(name)})())
    await credits.run_quality_guarantee_tick()
    assert orders == {"lead_assignments": [("delivered_at", True), ("id", False)], "lead_credits": [("created_at", True), ("id", False)]}
