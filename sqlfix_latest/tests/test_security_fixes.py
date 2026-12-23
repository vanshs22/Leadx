"""Holes found in the pre-deploy check. Each test fails without its fix."""
import asyncio
import base64

from app.integrations.prod import unsubscribe
from app.integrations.prod.net_safety import unsafe_config_url


def test_unsubscribe_token_takes_no_extra_text(monkeypatch):
    monkeypatch.setenv("UNSUBSCRIBE_SECRET", "s" * 40)
    token = unsubscribe.unsubscribe_url("t", "ab@x.test").split("token=")[1]
    assert unsubscribe.verify_token(token) == ("t", "ab@x.test")
    body, sig = token.rsplit(".", 1)
    body = base64.urlsafe_b64encode(base64.urlsafe_b64decode(body)).decode()
    assert body.endswith("=")
    assert unsubscribe.verify_token(f'{body}"><script>.{sig}') is None


def test_connector_cannot_point_inside_the_network(monkeypatch):
    monkeypatch.delenv("ALLOW_PRIVATE_OUTBOUND", raising=False)
    assert unsafe_config_url({"instance_url": "http://169.254.169.254/latest"})
    assert unsafe_config_url({"base_url": "http://localhost:6379"})
    assert unsafe_config_url({"instance_url": "https://1.1.1.1"}) is None


def test_delivery_refuses_an_internal_address(monkeypatch):
    from app.integrations.prod import crm_delivery as d
    monkeypatch.delenv("ALLOW_PRIVATE_OUTBOUND", raising=False)
    request = d.make_request(tenant_id="t", assignment_id="a", lead_id="l", provider="salesforce", stable_event_id="e", lead={})
    result = asyncio.run(d.execute_crm_delivery(request, {"instance_url": "http://127.0.0.1:9", "access_token": "x"}))
    assert result.safe_error_code == "connector_unsafe_address"


def test_ai_rewrite_text_is_not_markup(monkeypatch):
    from app.integrations.prod import email_composer as ec

    async def complete(prompt):
        return {"ok": True, "text": "SUBJECT: hi\nBODY:\n<img src=x onerror=alert(1)>"}

    monkeypatch.setattr(ec.llm_copy, "complete", complete)
    out = asyncio.run(ec.rewrite(subject="s", body="b", instruction="shorter"))
    assert "<img" not in out["body_html"]


def test_only_admins_erase_a_person():
    from app.crm.crm_extras_api import data_erase_contact
    from app.middleware.auth import require_admin
    assert data_erase_contact.__defaults__[0].dependency is require_admin


def test_forgotten_page_is_fetched_again():
    from app.integrations.prod import fetch_engine
    fetch_engine.get_engine().cache["https://x.test"] = (9e12, {"ok": True, "html": "old"})
    fetch_engine.forget("https://x.test")
    assert "https://x.test" not in fetch_engine.get_engine().cache
