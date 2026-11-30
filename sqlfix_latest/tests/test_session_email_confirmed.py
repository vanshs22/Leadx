"""A verified user must keep their email_confirmed_at after a reload (Supabase JWTs carry no such claim)."""
import asyncio

import httpx
import pytest

from app.api.prod import session_api


class _Client:
    def __init__(self, status=200, body=None, boom=False):
        self.calls, self.status, self.body, self.boom = 0, status, body or {}, boom

    async def get(self, url, headers=None):
        self.calls += 1
        if self.boom:
            raise httpx.ConnectError("down")
        return httpx.Response(self.status, json=self.body, request=httpx.Request("GET", url))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    session_api._CONFIRMED_AT_CACHE.clear()
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon")
    yield
    session_api._CONFIRMED_AT_CACHE.clear()


def _use(monkeypatch, client):
    import app.middleware.auth as auth

    async def getter():
        return client
    monkeypatch.setattr(auth, "_get_http_client", getter)


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_claim_is_used_without_a_network_call(monkeypatch):
    c = _Client(); _use(monkeypatch, c)
    assert run(session_api._email_confirmed_at({"sub": "u1", "email_confirmed_at": "2026-01-01T00:00:00Z"}, "t")) == "2026-01-01T00:00:00Z"
    assert c.calls == 0


def test_missing_claim_is_read_from_the_user_record_and_cached(monkeypatch):
    c = _Client(body={"email_confirmed_at": "2026-02-02T00:00:00Z"}); _use(monkeypatch, c)
    assert run(session_api._email_confirmed_at({"sub": "u2"}, "t")) == "2026-02-02T00:00:00Z"
    assert run(session_api._email_confirmed_at({"sub": "u2"}, "t")) == "2026-02-02T00:00:00Z"
    assert c.calls == 1


def test_unverified_user_stays_unverified(monkeypatch):
    c = _Client(body={"email_confirmed_at": None}); _use(monkeypatch, c)
    assert run(session_api._email_confirmed_at({"sub": "u3"}, "t")) is None


def test_transient_failure_is_not_cached_as_unverified(monkeypatch):
    bad = _Client(boom=True); _use(monkeypatch, bad)
    assert run(session_api._email_confirmed_at({"sub": "u4"}, "t")) is None
    good = _Client(body={"email_confirmed_at": "2026-03-03T00:00:00Z"}); _use(monkeypatch, good)
    assert run(session_api._email_confirmed_at({"sub": "u4"}, "t")) == "2026-03-03T00:00:00Z"
