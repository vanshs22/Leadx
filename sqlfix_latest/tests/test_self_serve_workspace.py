from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api.prod import workspace_api


@pytest.fixture
def db(fake_supabase, monkeypatch):
    monkeypatch.setattr(workspace_api, "get_supabase", lambda: fake_supabase)
    monkeypatch.setattr(workspace_api, "_confirmed", lambda sb, uid: uid != "unverified")
    fake_supabase.store.update({"tenants": [], "tenant_members": [], "tenant_invites": []})
    return fake_supabase


def test_creates_one_free_workspace_and_is_idempotent(db):
    first = workspace_api._create("u1", "jane@acme-roofing.com", None)
    second = workspace_api._create("u1", "jane@acme-roofing.com", None)
    assert first["created"] is True and second == {"tenant_id": first["tenant_id"], "created": False}
    [tenant] = db.rows("tenants")
    assert tenant["plan"] == "free" and tenant["name"] == "Acme Roofing"
    [member] = db.rows("tenant_members")
    assert member["role"] == "owner" and member["auth_user_id"] == "u1"


def test_refuses_unverified_users_and_pending_invites(db):
    with pytest.raises(HTTPException) as exc:
        workspace_api._create("unverified", "a@b.com", None)
    assert exc.value.status_code == 403
    db.store["tenant_invites"].append({"id": "i1", "email": "joe@b.com", "status": "pending"})
    with pytest.raises(HTTPException) as exc:
        workspace_api._create("u2", "joe@b.com", None)
    assert exc.value.status_code == 409 and not db.rows("tenants")


def test_default_name_uses_company_domain_but_not_free_mail():
    assert workspace_api.default_name("x@northstar-dental.com") == "Northstar Dental"
    assert workspace_api.default_name("sam@gmail.com") == "sam's workspace"
