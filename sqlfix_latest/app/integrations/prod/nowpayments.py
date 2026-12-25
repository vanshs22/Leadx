"""Crypto (USDC/USDT) through NOWPayments: one payment for a month or a year of a plan, or for a lead pack. Nothing renews.

A notification (IPN) is only a signal. It names a payment; this module asks NOWPayments for that payment and the database checks the
price against the one saved when the payment page was made. API: https://documenter.getpostman.com/view/7907941/2s93JusNJt
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.core.plans import LEAD_PACKS, PLAN_CATALOG_VERSION, PLANS, catalog_snapshot, list_limit, plan_limit
from app.integrations.prod.notifications import notify_sync
from app.integrations.prod.plan_change import FREE, NO_PENDING
from app.memory.supabase_client import get_supabase

_log = logging.getLogger("lead_engine.billing")


class NowPaymentsError(RuntimeError):
    """NOWPayments refused the request or could not be reached."""


class _Number(str):
    """A number exactly as it was sent: Python and JavaScript write some numbers differently, and the signature covers the text."""


def configured() -> bool:
    """Both keys are needed: without the IPN secret a payment could never be confirmed."""
    return bool(os.getenv("NOWPAYMENTS_API_KEY", "").strip() and os.getenv("NOWPAYMENTS_IPN_SECRET", "").strip())


def _call(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    base = "https://api.nowpayments.io"
    # Test hook, like RAZORPAY_API_BASE: ignored in production and staging.
    if os.getenv("ENVIRONMENT", "development").lower() not in {"production", "prod", "staging"}:
        base = os.getenv("NOWPAYMENTS_API_BASE", "").strip().rstrip("/") or base
    try:
        r = httpx.request(method, f"{base}/v1/{path}", headers={"x-api-key": os.getenv("NOWPAYMENTS_API_KEY", "").strip()}, timeout=10, **kwargs)
    except httpx.HTTPError as exc:
        raise NowPaymentsError(type(exc).__name__) from exc
    if r.status_code >= 400:
        _log.warning("nowpayments %s %s -> %s", method, path.split("/")[0], r.status_code)
        raise NowPaymentsError(f"status_{r.status_code}")
    return r.json()


def _text(value: Any, lists_as_objects: bool) -> str:
    if isinstance(value, _Number):
        return str(value)
    if isinstance(value, list) and lists_as_objects:
        value = {str(i): item for i, item in enumerate(value)}
        return "{" + ",".join(f"{json.dumps(k)}:{_text(v, True)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_text(v, False) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{_text(value[k], lists_as_objects)}" for k in sorted(value)) + "}"
    return json.dumps(value, ensure_ascii=False)


def read_ipn(body: bytes, signature: str) -> dict[str, Any] | None:
    """The message, or None when its signature is wrong. HMAC-SHA512 over the JSON with sorted keys."""
    secret = os.getenv("NOWPAYMENTS_IPN_SECRET", "").strip()
    try:
        message = json.loads(body, parse_float=_Number, parse_int=_Number)
        if not secret or not isinstance(message, dict):
            return None
        # Their JavaScript sample turns lists into objects and their PHP and Python samples do not, so both forms are accepted.
        texts = [_text(message, False).encode(), _text(message, True).encode()]
    except (ValueError, RecursionError):
        return None
    sent = signature.strip().lower().encode()
    return message if any([hmac.compare_digest(hmac.new(secret.encode(), t, hashlib.sha512).hexdigest().encode(), sent) for t in texts]) else None


def plan_price(plan: str, interval: str) -> int:
    """USD for the whole period."""
    return int(PLANS[plan]["price_annual"]) * 12 if interval == "annual" else int(PLANS[plan]["price_monthly"])


def create_checkout(tenant_id: str, origin: str, *, plan: str | None = None, interval: str | None = None, pack: str | None = None) -> str:
    """Make a payment page and save what must be paid for it. Returns its address."""
    if pack:
        spec = LEAD_PACKS[pack]
        price, title = int(spec["USD"]), spec["name"]
        bought: dict[str, Any] = {"pack_kind": spec["kind"], "pack_leads": spec["leads"]}
        back, cancel = f"{origin}/settings/billing?pack=1", f"{origin}/settings/billing"
    else:
        price, title = plan_price(str(plan), str(interval)), f"{PLANS[str(plan)]['name']} plan, 1 {'year' if interval == 'annual' else 'month'}"
        bought = {"plan": plan, "billing_interval": interval}
        back, cancel = f"{origin}/checkout?success=1&plan={plan}", f"{origin}/pricing?canceled=1"
    api = (os.getenv("PUBLIC_API_URL") or os.getenv("PUBLIC_APP_URL") or "http://localhost:8000").strip().rstrip("/")
    page = _call("POST", "invoice", json={
        "price_amount": price, "price_currency": "usd", "order_id": uuid.uuid4().hex, "order_description": f"Acelune: {title}",
        "ipn_callback_url": f"{api}/billing/webhook/crypto", "success_url": back, "cancel_url": cancel, "partially_paid_url": cancel})
    if not page.get("id") or not page.get("invoice_url"):
        raise NowPaymentsError("no_invoice")
    get_supabase().table("crypto_payments").insert({"payment_ref": str(page["id"]), "tenant_id": tenant_id, "amount": price * 100, "currency": "USD", **bought}).execute()
    return str(page["invoice_url"])


def _notice(row: dict[str, Any], payment_id: str, kind: str, title: str, body: str) -> None:
    """One message to the operators for each problem of a payment."""
    key = f"{kind}:{payment_id}"
    if row.get("notice") == key:
        return
    notify_sync(scope="admin", kind=kind, severity="critical", tenant_id=row["tenant_id"], title=title, body=f"{body} NOWPayments payment {payment_id}, invoice {row['payment_ref']}.")
    get_supabase().table("crypto_payments").update({"notice": key}).eq("payment_ref", row["payment_ref"]).execute()


def apply_payment(payment_id: str) -> str:
    """Apply what NOWPayments reports for this payment now. Safe to repeat."""
    if not re.fullmatch(r"\d{1,24}", payment_id):
        return "ignored"
    sb, pay = get_supabase(), _call("GET", f"payment/{payment_id}")
    rows = sb.table("crypto_payments").select("*").eq("payment_ref", str(pay.get("invoice_id") or "")).limit(1).execute().data or []
    if not rows or str(pay.get("payment_id")) != payment_id:
        return "ignored"
    row, status = rows[0], str(pay.get("payment_status") or "")
    if status not in {"finished", "partially_paid"}:
        # Saved so that the hourly job can ask again if the last message gets lost.
        sb.table("crypto_payments").update({"payment_id": payment_id}).eq("payment_ref", row["payment_ref"]).eq("state", "open").execute()
        return "waiting"
    if pay.get("parent_payment_id"):
        # A later deposit to the same address can be "finished" for any amount, so a person decides.
        _notice(row, payment_id, "billing.crypto_review", "Check a second crypto deposit", "A customer sent more money to an address that was already used. Nothing was activated for it.")
        return "review"
    if status == "partially_paid":
        _notice(row, payment_id, "billing.crypto_underpaid", "A crypto payment is too small", "A customer paid less than the price. Nothing was activated. Refund it, or ask the customer to pay again.")
        return "underpaid"
    try:
        cents = Decimal(str(pay.get("price_amount"))) * 100
        amount = int(cents) if cents == cents.to_integral_value() else -1
    except (InvalidOperation, ValueError, OverflowError):
        amount = -1
    plan, interval = row.get("plan") or "free", row.get("billing_interval")
    result = str(sb.rpc("leadx_apply_crypto_payment", {
        "p_payment_ref": row["payment_ref"], "p_payment_id": payment_id, "p_amount": amount, "p_currency": str(pay.get("price_currency") or ""),
        "p_verified_limit": plan_limit(plan), "p_list_limit": list_limit(plan), "p_allow_tier_b": bool(PLANS[plan]["allow_tier_b"]),
        "p_catalog_version": PLAN_CATALOG_VERSION, "p_snapshot": catalog_snapshot(plan, interval)}).execute().data)
    if result == "mismatch":
        _notice(row, payment_id, "billing.crypto_review", "A crypto payment has the wrong price", "The price or currency is not the one of the payment page. Nothing was activated.")
    elif result == "refund":
        _notice(row, payment_id, "billing.refund_needed", "Refund a double payment", "A customer paid with crypto but already has this plan by card, a bigger plan, or had already paid this page. Nothing was activated for it.")
    return result


def expire_plans() -> int:
    """End plans whose paid time is over. A renewal that arrives first moves the date, so the same filter protects it."""
    now = datetime.now(timezone.utc).isoformat()
    return len(get_supabase().table("tenants").update({
        **FREE, **NO_PENDING, "billing_status": "canceled", "billing_cancel_at_period_end": False, "crypto_paid_until": None,
        "billing_catalog_version": PLAN_CATALOG_VERSION, "billing_plan_snapshot": catalog_snapshot("free")}).lte("crypto_paid_until", now).execute().data or [])


def sync_due() -> dict[str, int]:
    """Ask again about payments that were started, then end the plans that ran out. A payment stays open for 7 days at NOWPayments."""
    checked = failed = 0
    if configured():
        since = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
        rows = (get_supabase().table("crypto_payments").select("payment_id").eq("state", "open").not_.is_("payment_id", "null").gt("created_at", since)
                .order("created_at", desc=True).limit(500).execute().data or [])
        for row in rows:
            checked += 1
            try:
                apply_payment(row["payment_id"])
            except Exception as exc:
                failed += 1
                _log.warning("nowpayments sync failed: %s", type(exc).__name__)
    return {"crypto_checked": checked, "crypto_failed": failed, "crypto_expired": expire_plans()}
