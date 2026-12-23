"""GET /auth/session/live-token hands the session's access token to the Realtime socket, and only to a valid cookie session."""
from fastapi.testclient import TestClient

from app.api.prod import session_api
from app.app_service import app


def _client():
    return TestClient(app, raise_server_exceptions=False)


def test_requires_a_session_cookie():
    with _client() as c:
        assert c.get("/auth/session/live-token").status_code == 401


def test_garbage_cookie_is_rejected():
    with _client() as c:
        c.cookies.set(session_api.ACCESS_COOKIE, "abc.def.ghi")
        assert c.get("/auth/session/live-token").status_code == 401


def test_valid_session_gets_token_uncacheable_and_without_refresh_token(monkeypatch):
    async def verify(token):
        return {"sub": "user-1", "iss": "https://x.supabase.co/auth/v1", "exp": 4102444800}
    monkeypatch.setattr(session_api, "_verify_supabase_jwt", verify)
    with _client() as c:
        c.cookies.set(session_api.ACCESS_COOKIE, "the-access-token")
        c.cookies.set(session_api.REFRESH_COOKIE, "the-refresh-token")
        r = c.get("/auth/session/live-token")
    assert r.status_code == 200
    body = r.json()
    assert body["token"] == "the-access-token"
    assert "the-refresh-token" not in r.text and "refresh" not in body
    assert r.headers["cache-control"] == "no-store"


def test_local_synthetic_issuer_is_refused(monkeypatch):
    async def verify(token):
        return {"sub": "local", "iss": "leadx-local", "exp": 4102444800}
    monkeypatch.setattr(session_api, "_verify_supabase_jwt", verify)
    with _client() as c:
        c.cookies.set(session_api.ACCESS_COOKIE, "x")
        assert c.get("/auth/session/live-token").status_code == 401
