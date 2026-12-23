"""The three triggers the automations screen offers must actually be raised."""
from types import SimpleNamespace
from uuid import uuid4

from app.crm import crm_entities_api as deals
from app.integrations.prod import automation_engine


def _setup(fake_supabase, monkeypatch):
    events = []
    monkeypatch.setattr(automation_engine, "enqueue_event", lambda *a: events.append(a))
    monkeypatch.setattr(deals, "_sb", lambda: fake_supabase)
    ids = {k: str(uuid4()) for k in ("tenant", "deal", "s1", "s2")}
    fake_supabase.store.update({
        "deals": [{"id": ids["deal"], "tenant_id": ids["tenant"], "stage_id": ids["s1"], "title": "Acme", "source_assignment_id": "a1"}],
        "deal_stages": [{"id": ids["s1"], "tenant_id": ids["tenant"], "slug": "new", "name": "New"},
                        {"id": ids["s2"], "tenant_id": ids["tenant"], "slug": "won", "name": "Won", "is_won": True}],
    })
    return events, ids, SimpleNamespace(tenant_id=ids["tenant"], user_id="u1", email="a@b.c", role="admin")


def test_moving_a_deal_raises_the_trigger_once(fake_supabase, monkeypatch):
    events, ids, ctx = _setup(fake_supabase, monkeypatch)
    move = deals.DealStageMove(stage_id=ids["s2"])
    deals.move_deal_stage(ids["tenant"], ids["deal"], move, ctx)
    deals.move_deal_stage(ids["tenant"], ids["deal"], move, ctx)  # already there: nothing changed
    assert [(e[1], e[4]["stage_slug"], e[4]["assignment_id"]) for e in events] == [("deal.stage_changed", "won", "a1")]


def test_editing_a_deals_stage_raises_it_too(fake_supabase, monkeypatch):
    events, ids, ctx = _setup(fake_supabase, monkeypatch)
    deals.update_deal(ids["tenant"], ids["deal"], deals.DealUpdate(stage_id=ids["s2"]), ctx)
    deals.update_deal(ids["tenant"], ids["deal"], deals.DealUpdate(title="Acme 2"), ctx)
    assert [e[1] for e in events] == ["deal.stage_changed"]


def test_a_broken_queue_does_not_fail_the_save(monkeypatch):
    def boom(*a):
        raise RuntimeError("queue down")
    monkeypatch.setattr(automation_engine, "enqueue_event", boom)
    automation_engine.try_enqueue("t", "lead.score_changed", "assignment", "a", {}, "k")


def test_every_offered_trigger_is_raised_somewhere():
    from pathlib import Path
    from app.api.prod.revenue_os_api import ALLOWED_AUTOMATION_EVENTS
    root = Path(__file__).resolve().parents[1] / "app"
    source = "".join(p.read_text() for p in root.rglob("*.py") if p.name not in ("revenue_os_api.py", "automation_engine.py"))
    assert [e for e in ALLOWED_AUTOMATION_EVENTS if f'"{e}"' not in source] == []
