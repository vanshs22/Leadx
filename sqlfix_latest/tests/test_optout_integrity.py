"""An opt-out request that is not stored must never be reported as done, and an unsubscribe must stop the person in every tenant."""
import asyncio

import pytest

from app.integrations.prod import suppression, unsubscribe


class _Table:
    def __init__(self, db, name): self.db, self.name = db, name
    def insert(self, row): self.row = row; return self
    def execute(self):
        err = self.db.errors.get(self.name)
        if err:
            raise err
        return type("R", (), {"data": []})()


class _DB:
    def __init__(self, errors=None): self.errors = errors or {}
    def table(self, n): return _Table(self, n)


class _PgError(Exception):
    def __init__(self, msg, code=""): super().__init__(msg); self.code = code


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_stored_opt_out_is_ok(monkeypatch):
    monkeypatch.setattr(suppression, "_sb", lambda: _DB())
    assert run(suppression.add_global_opt_out(email="A@B.com"))["ok"] is True


def test_duplicate_opt_out_is_still_success(monkeypatch):
    monkeypatch.setattr(suppression, "_sb", lambda: _DB({"global_opt_out": _PgError('duplicate key value violates unique constraint', "23505")}))
    out = run(suppression.add_global_opt_out(email="a@b.com"))
    assert out["ok"] is True and out["duplicate"] is True


def test_a_database_failure_is_raised_not_reported_as_ok(monkeypatch):
    monkeypatch.setattr(suppression, "_sb", lambda: _DB({"global_opt_out": _PgError("connection reset")}))
    with pytest.raises(_PgError):
        run(suppression.add_global_opt_out(email="a@b.com"))


def test_unsubscribe_surfaces_a_global_opt_out_failure(monkeypatch):
    calls = []

    class SB:
        def table(self, n):
            calls.append(n)
            return type("T", (), {"upsert": lambda s, *a, **k: s, "execute": lambda s: type("R", (), {"data": []})()})()

    async def boom(**kw): raise RuntimeError("global opt-out store down")
    monkeypatch.setattr(unsubscribe, "get_supabase", lambda: SB())
    monkeypatch.setattr(suppression, "add_global_opt_out", boom)
    with pytest.raises(RuntimeError):
        run(unsubscribe.process_unsubscribe("t1", "a@b.com"))
    assert "email_optouts" in calls          # the per-tenant opt-out was stored before the failure surfaced
