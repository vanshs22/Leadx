"""Sign-up by emailed code: public endpoints, so the code, the limits and the account rules carry the security."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.prod import email_verification_api as api
from app.integrations.prod import email_outreach, email_verification as ev, ses_domain


@pytest.mark.parametrize("key,expected", [("re_x", "resend"), ("", "ses")])
def test_code_goes_through_resend_when_configured_else_ses(monkeypatch, key, expected):
    async def resend(*a, **k): return {"ok": True, "provider": "resend"}
    async def ses(*a, **k): return {"ok": True, "provider": "ses"}
    monkeypatch.setenv("RESEND_API_KEY", key)
    monkeypatch.setattr(email_outreach, "send_via_resend", resend)
    monkeypatch.setattr(ses_domain, "send_via_ses", ses)
    assert asyncio.run(ev._send("a@b.com", "123456"))["provider"] == expected


class _Codes:
    """One active code; counts attempts the way consume_email_verification_attempt does."""
    def __init__(self, code):
        self.row = {"id": "c1", "code_hash": ev._hash("a@b.com", code), "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}
        self.attempts, self.used, self.op = 0, False, "select"
    def table(self, _): self.op = "select"; return self
    def update(self, _): self.op = "update"; return self
    def rpc(self, *_): self.op = "rpc"; return self
    def __getattr__(self, _): return lambda *a, **k: self
    def execute(self):
        if self.op == "rpc":
            allowed = self.attempts < 5; self.attempts += allowed
            return SimpleNamespace(data=allowed or None)
        rows = [] if self.used else [self.row]
        if self.op == "update": self.used = True
        return SimpleNamespace(data=rows)


@pytest.fixture
def codes(monkeypatch):
    monkeypatch.setenv("EMAIL_VERIFICATION_SECRET", "s")
    box = _Codes("123456"); monkeypatch.setattr(ev, "get_supabase", lambda: box)
    return box


def test_code_works_once(codes):
    assert asyncio.run(ev.verify_code("A@b.com", "123456"))["ok"]
    assert not asyncio.run(ev.verify_code("a@b.com", "123456"))["ok"]


def test_correct_code_is_refused_after_five_wrong_ones(codes):
    for _ in range(5): assert not asyncio.run(ev.verify_code("a@b.com", "000000"))["ok"]
    assert asyncio.run(ev.verify_code("a@b.com", "123456")) == {"ok": False, "error": "too_many_attempts"}


class _Exists(Exception):
    code = "email_exists"


@pytest.mark.parametrize("confirmed,opened", [(None, True), ("2026-01-01", False)])
def test_existing_account_changes_only_while_unconfirmed(monkeypatch, confirmed, opened):
    changed = []
    def create_user(_): raise _Exists
    admin = SimpleNamespace(create_user=create_user, update_user_by_id=lambda uid, a: changed.append(a),
                            generate_link=lambda _: SimpleNamespace(user=SimpleNamespace(id="u", email_confirmed_at=confirmed)))
    monkeypatch.setattr(ev, "get_supabase", lambda: SimpleNamespace(auth=SimpleNamespace(admin=admin)))
    assert ev.open_account("a@b.com", "new-password") is opened
    assert changed == ([{"password": "new-password", "email_confirm": True}] if opened else [])


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api, "check_rate_limit", lambda *a: None)
    app = FastAPI(); app.include_router(api.router)
    return TestClient(app)


def test_no_account_without_the_code(client, monkeypatch):
    async def wrong(*a): return {"ok": False, "error": "invalid_code"}
    monkeypatch.setattr(api, "verify_code", wrong)
    monkeypatch.setattr(api, "open_account", lambda *a: pytest.fail("account opened without the code"))
    assert client.post("/auth/email/verify-code", json={"email": "a@b.com", "code": "000000", "password": "long-enough"}).status_code == 400


def test_short_password_does_not_spend_the_code(client, monkeypatch):
    monkeypatch.setattr(api, "verify_code", lambda *a: pytest.fail("code spent"))
    assert client.post("/auth/email/verify-code", json={"email": "a@b.com", "code": "123456", "password": "short"}).status_code == 400


def test_every_message_reaches_the_customer():
    import re
    from pathlib import Path
    from app.layers.telemetry import public_error
    messages = re.findall(r'HTTPException\(\d+, "([^"]+)"\)', Path(api.__file__).read_text())
    assert len(messages) == 7
    assert [public_error(m) for m in messages] == messages


def test_sending_is_limited_and_hides_provider_errors(client, monkeypatch):
    limits = []
    async def fail(_): raise RuntimeError("provider secret detail")
    monkeypatch.setattr(api, "check_rate_limit", lambda who, action, n, window: limits.append((action, n)))
    monkeypatch.setattr(api, "issue_code", fail)
    answer = client.post("/auth/email/send-code", json={"email": "a@b.com"})
    assert answer.status_code == 503 and "secret" not in answer.text
    assert limits == [("email_verification_send_ip", 20), ("email_verification_send_email", 5)]
