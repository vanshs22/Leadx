from datetime import datetime, timezone

import pytest

from app.integrations.prod import calls, first_touch


def test_quiet_hours_follow_the_lead_and_are_strict_when_unknown():
    noon_ny = datetime(2026, 1, 7, 17, 0, tzinfo=timezone.utc)  # 12:00 New York, 09:00 Los Angeles, 07:00 Honolulu
    assert calls.too_late("NY", "US", noon_ny) is None
    assert calls.too_late("CA", "US", noon_ny) is None
    assert "Honolulu" in calls.too_late("", "US", noon_ny)
    assert calls.too_late("NY", "US", datetime(2026, 1, 7, 3, 0, tzinfo=timezone.utc))  # 22:00 the night before
    assert calls.too_late("", "GB", noon_ny) is None


def test_send_refuses_bad_numbers_and_missing_keys_without_calling_twilio(monkeypatch):
    monkeypatch.setattr(first_touch.httpx, "post", lambda *a, **k: pytest.fail("no call expected"))
    cfg = {"account_sid": "AC" + "0" * 32, "auth_token": "t", "from_number": "+12125550100"}
    with pytest.raises(ValueError):
        first_touch.send_from_account(cfg, "sms", "212 555 0101", "hi")
    with pytest.raises(ValueError):
        first_touch.send_from_account({"account_sid": "nope"}, "sms", "+12125550101", "hi")
    with pytest.raises(ValueError):
        first_touch.send_from_account(cfg, "call", "+12125550101", "")  # no phone of their own to ring


def test_send_uses_the_customers_account_and_escapes_the_call_script(monkeypatch):
    seen = {}

    class Reply:
        status_code = 201

        def json(self):
            return {"sid": "SM1"}

    monkeypatch.setattr(first_touch.httpx, "post", lambda url, **kw: seen.update(url=url, **kw) or Reply())
    cfg = {"account_sid": "AC" + "a" * 32, "auth_token": "t", "from_number": "+12125550100", "my_phone": "+1 (212) 555-0199", "whatsapp_from": "+12125550100"}
    assert first_touch.send_from_account(cfg, "call", "+12125550101", "") == "SM1"
    assert seen["url"].endswith("/Calls.json") and seen["data"]["To"] == "+12125550199" and "<Dial>+12125550101</Dial>" in seen["data"]["Twiml"]
    first_touch.send_from_account(cfg, "whatsapp", "+12125550101", "hello")
    assert seen["data"]["To"] == "whatsapp:+12125550101" and seen["data"]["Body"] == "hello"
