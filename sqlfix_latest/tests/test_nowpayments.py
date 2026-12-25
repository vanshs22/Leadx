import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app.api.prod import billing_api
from app.integrations.prod import nowpayments as np
from app.integrations.prod import razorpay


def sign(text): return hmac.new(b"s", text.encode(), hashlib.sha512).hexdigest()


def test_signature_covers_the_sorted_message_as_it_was_written(monkeypatch):
    monkeypatch.setenv("NOWPAYMENTS_IPN_SECRET", "s")
    body = '{"b": 15, "a": {"z": 1e-7, "y": null}, "n": 0.10, "t": "\u00e9/"}'
    good = sign('{"a":{"y":null,"z":1e-7},"b":15,"n":0.10,"t":"\u00e9/"}')
    assert np.read_ipn(body.encode(), good)["b"] == "15"
    assert np.read_ipn(body.replace("15", "16").encode(), good) is None
    assert np.read_ipn(body.encode(), "") is None and np.read_ipn(body.encode(), "\u00e9") is None
    for text in ('{"ids":[1,2]}', '{"ids":{"0":1,"1":2}}'):  # the two forms in NOWPayments' own samples
        assert np.read_ipn(b'{"ids":[1,2]}', sign(text))
    assert np.read_ipn(b"[]", sign("[]")) is None and np.read_ipn(b"[" * 100000, "x") is None
    monkeypatch.delenv("NOWPAYMENTS_IPN_SECRET")
    assert np.read_ipn(b"{}", hmac.new(b"", b"{}", hashlib.sha512).hexdigest()) is None


def test_prices_and_methods(monkeypatch):
    assert (np.plan_price("growth", "monthly"), np.plan_price("growth", "annual")) == (149, 119 * 12)
    for key in ("BILLING_PROVIDER", "STRIPE_SECRET_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "NOWPAYMENTS_IPN_SECRET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NOWPAYMENTS_API_KEY", "k")
    assert billing_api._methods() == []  # without the IPN secret nothing could be confirmed
    monkeypatch.setenv("NOWPAYMENTS_IPN_SECRET", "s")
    assert billing_api._methods() == ["crypto"] and billing_api._provider() == "crypto"
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk")
    assert billing_api._methods() == ["stripe", "crypto"] and billing_api._provider() == "stripe"


def test_bad_payment_id_never_reaches_the_provider(monkeypatch):
    monkeypatch.setattr(np, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    assert np.apply_payment("../invoice/1") == "ignored" and np.apply_payment("") == "ignored"


@pytest.mark.parametrize("days,refused", [(20, True), (3, False), (None, False)])
def test_late_razorpay_payment_keeps_the_time_paid_with_crypto(monkeypatch, days, refused):
    until = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat() if days else None
    tenant = {"id": "t1", "plan": "growth", "billing_status": "active", "razorpay_subscription_id": None, "crypto_paid_until": until}
    chain = MagicMock()
    for step in ("table", "select", "eq", "limit", "update", "lte"):
        getattr(chain, step).return_value = chain
    chain.execute.side_effect = [MagicMock(data=[]), MagicMock(data=[tenant]), MagicMock(data=[tenant]), MagicMock(data=[tenant])]
    monkeypatch.setattr(razorpay, "get_supabase", lambda: chain)
    monkeypatch.setattr(razorpay, "_call", lambda *a, **k: {"status": "active", "plan_id": "p", "notes": {"tenant_id": "t1"}})
    monkeypatch.setattr(razorpay, "_plan_for", lambda _: ("agency", "monthly"))
    not_wanted = MagicMock(return_value="refund_needed")
    monkeypatch.setattr(razorpay, "_not_wanted", not_wanted)
    assert razorpay.sync_subscription("sub_1") == ("refund_needed" if refused else "active")
    assert not_wanted.called is refused and chain.update.called is not refused
