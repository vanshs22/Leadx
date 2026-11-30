"""Campaign copy approval: nothing AI-written goes out unreviewed unless its claims are backed by evidence."""
import asyncio

import pytest

from app.integrations.prod import autonomous_copy as ac


class _Q:
    def __init__(self, db, name): self.db, self.name, self.f, self.pending = db, name, [], None
    def select(self, *a, **k): return self
    def eq(self, c, v): self.f.append((c, v)); return self
    def limit(self, n): return self
    def upsert(self, row, **k): self.pending = row; return self
    def execute(self):
        if self.pending is not None:
            self.db.saved.append(self.pending)
            return type("R", (), {"data": [self.pending]})()
        rows = [r for r in self.db.rows.get(self.name, []) if all(r.get(c) == v for c, v in self.f)]
        return type("R", (), {"data": rows})()


class _DB:
    def __init__(self, auto_send):
        self.saved = []
        self.rows = {
            "campaign_email_copies": [],
            "autonomous_campaigns": [{"id": "c1", "name": "C", "offer": "SEO", "goal": "call", "auto_send": auto_send, "tenant_id": "t1"}],
            "lead_assignments": [{"id": "a1", "lead_id": "l1"}],
            "leads_global": [{"id": "l1", "name": "Acme Roofing", "city": "Austin", "website": "https://acmeroofing.com", "review_count": 80, "google_rating": 4.7}],
            "scores": [], "enrichment": [{"lead_id": "l1", "services": ["roof repair"]}],
        }
    def table(self, n): return _Q(self, n)


def run(coro): return asyncio.new_event_loop().run_until_complete(coro)


def _copy(monkeypatch, auto_send, llm):
    db = _DB(auto_send)
    monkeypatch.setattr(ac, "_sb", lambda: db)
    monkeypatch.setattr(ac, "outreach_profile", lambda t: {"product_description": "SEO for roofers"})
    monkeypatch.setattr(ac, "_record_ai_cost", lambda *a, **k: None)
    import app.integrations.prod.llm_copy as lc

    async def fake(prompt): return llm
    monkeypatch.setattr(lc, "write_personalized_email", fake)
    return run(ac.get_or_create_copy("c1", "e1", "a1", 1, "Hi", "<p>Hi</p>", "Hi")), db


GROUNDED = {"ok": True, "provider": "openai", "subject": "Acme Roofing", "body_html": "<p>Acme Roofing in Austin has 80 reviews. Worth a quick call?</p>",
            "body_text": "Acme Roofing in Austin has 80 reviews. Worth a quick call?", "evidence": {}}
SPAMMY = {"ok": True, "provider": "openai", "subject": "Acme Roofing",
          "body_html": "<p>Acme Roofing in Austin has 80 reviews. Act now, 100% free, guaranteed, risk-free! "
                       "<a href='https://a.example'>a</a> <a href='https://b.example'>b</a> <a href='https://c.example'>c</a> <a href='https://d.example'>d</a></p>",
          "body_text": "Acme Roofing in Austin has 80 reviews. Act now, 100% free, guaranteed, risk-free!", "evidence": {}}
UNGROUNDED = {"ok": True, "provider": "openai", "subject": "Hello", "body_html": "<p>I noticed your website uses an outdated checkout and you recently hired five engineers.</p>",
              "body_text": "I noticed your website uses an outdated checkout and you recently hired five engineers.", "evidence": {}}


def test_approval_mode_holds_every_draft(monkeypatch):
    copy, _ = _copy(monkeypatch, auto_send=False, llm=GROUNDED)
    assert copy["approved"] is False


def test_auto_send_releases_a_grounded_draft(monkeypatch):
    copy, _ = _copy(monkeypatch, auto_send=True, llm=GROUNDED)
    assert copy["approved"] is True


def test_auto_send_still_holds_a_draft_with_unsupported_claims(monkeypatch):
    copy, _ = _copy(monkeypatch, auto_send=True, llm=UNGROUNDED)
    assert copy["approved"] is False
    assert copy["evidence"]["claims_held_for_review"]


def test_approval_mode_holds_the_template_when_the_llm_is_down(monkeypatch):
    copy, _ = _copy(monkeypatch, auto_send=False, llm={"ok": False, "error": "no_key"})
    assert copy["approved"] is False


def test_auto_send_template_fallback_is_approved(monkeypatch):
    copy, _ = _copy(monkeypatch, auto_send=True, llm={"ok": False, "error": "no_key"})
    assert copy["approved"] is True


def test_the_sequence_gate_requires_exactly_true():
    import inspect
    from app.integrations.prod import sequences
    src = inspect.getsource(sequences.process_due_sends)
    assert 'draft.get("approved") is not True' in src and 'is False' not in src.split('draft.get("approved")')[1][:20]


def test_auto_send_holds_a_spammy_or_link_heavy_draft(monkeypatch):
    copy, _ = _copy(monkeypatch, auto_send=True, llm=SPAMMY)
    assert copy["approved"] is False and copy["evidence"]["lint_held_for_review"]
