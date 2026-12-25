"""Every route, called by people who must not get in. A new route is covered without editing this file."""
import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import app_service
from app.middleware import auth
from app.middleware import rate_limit as app_service_rate_limit

A, B = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


def routes():
    for r in app_service.app.routes:
        if isinstance(r, APIRoute):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                yield m, r.path


def call(client, method, path, tenant, headers=None):
    url = re.sub(r"\{[^}]+\}", "x1", path.replace("{tenant_id}", tenant))
    return client.request(method, url, headers=headers or {}, json={} if method != "GET" else None).status_code


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(auth, "ALLOW_DEV_BYPASS", False)
    monkeypatch.setenv("RATE_LIMIT_API_PER_MINUTE", "100000")
    monkeypatch.setenv("LEAD_ENGINE_SERVICE_KEY", "k" * 40)
    app_service_rate_limit._memory._hits.clear() if hasattr(app_service_rate_limit._memory, "_hits") else None
    return TestClient(app_service.app, raise_server_exceptions=False)


def signed_in(monkeypatch, role):
    async def jwt(token):
        return {"sub": "u1", "email": "u1@a.test"}

    async def verified(payload, token):
        return True

    async def membership(user_id, tenant_id, email):
        if tenant_id not in (None, A):
            return []
        return [{"tenant_id": A, "role": role, "auth_user_id": "u1", "status": "active"}]

    monkeypatch.setattr(auth, "_verify_supabase_jwt", jwt)
    monkeypatch.setattr(auth, "_email_verified", verified)
    monkeypatch.setattr(auth, "_rest_membership", membership)
    auth._membership_cache.clear()
    return {"Authorization": "Bearer t"}


# Open by design: sign-in, health, public pages, and links or webhooks that carry their own token or signature.
PUBLIC = ("/auth/session", "/auth/email/send-code", "/auth/email/verify-code", "/health", "/public/", "/crm/public/", "/unsubscribe", "/crm/unsubscribe", "/crm/sample-pack/public",
          "/crm/webhooks/", "/billing/webhook", "/crm/integrations/oauth/{provider}/callback")


def test_anonymous(client, fake_supabase):
    open_to_all = [(m, p, c) for m, p in routes() if (c := call(client, m, p, A)) not in (401, 403)]
    assert [f"{c} {m} {p}" for m, p, c in open_to_all if p != "/" and not p.startswith(PUBLIC)] == []


def test_other_customer(client, fake_supabase, monkeypatch):
    h = signed_in(monkeypatch, "owner")
    leaked = [f"{c} {m} {p}" for m, p in routes() if "{tenant_id}" in p and (c := call(client, m, p, B, h)) not in (401, 403)]
    assert leaked == []


def test_viewer_cannot_write(client, fake_supabase, monkeypatch):
    h = signed_in(monkeypatch, "viewer")
    wrote = [f"{c} {m} {p}" for m, p in routes() if "{tenant_id}" in p and m != "GET" and (c := call(client, m, p, A, h)) not in (401, 403)]
    assert [w for w in wrote if not w.endswith(auth._VIEWER_WRITES)] == []
