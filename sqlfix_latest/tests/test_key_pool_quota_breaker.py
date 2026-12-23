"""A provider that answers 'Not enough credits' (HTTP 400, reason only in the body) must stop being called."""
import asyncio

import httpx
import pytest

from app.integrations.prod import key_pool


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    key_pool._QUOTA_COOLDOWN.clear()
    key_pool._POOL_EMPTY_UNTIL.clear()
    monkeypatch.setenv("SERPER_API_KEY", "env-only-key-1234567890")
    monkeypatch.setattr(key_pool, "get_supabase", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    yield
    key_pool._QUOTA_COOLDOWN.clear()
    key_pool._POOL_EMPTY_UNTIL.clear()


def _status_error(code, body):
    request = httpx.Request("POST", "https://google.serper.dev/search")
    response = httpx.Response(code, text=body, request=request)
    return httpx.HTTPStatusError("client error", request=request, response=response)


def test_quota_text_in_response_body_is_classified_as_quota():
    assert key_pool._is_quota_error(_status_error(400, '{"message":"Not enough credits","statusCode":400}'))
    assert not key_pool._is_quota_error(_status_error(400, '{"message":"bad request: q is required"}'))


def test_env_only_key_is_cooled_after_a_quota_error_and_not_retried():
    calls = []

    async def call(key):
        calls.append(key)
        raise _status_error(400, '{"message":"Not enough credits"}')

    async def go():
        with pytest.raises(Exception):
            await key_pool.with_key_rotation("serper", call)
        n_after_first = len(calls)
        with pytest.raises(key_pool.KeyPoolExhausted):
            await key_pool.with_key_rotation("serper", call)   # breaker open: no provider call
        return n_after_first

    n_first = asyncio.run(go())
    assert n_first == 1 and len(calls) == 1


def test_cooldown_expires(monkeypatch):
    key_pool._cool("serper", "k", 1)
    assert key_pool._cooling("serper", "k")
    key_pool._QUOTA_COOLDOWN[("serper", "k")] = 0.0
    assert not key_pool._cooling("serper", "k")
