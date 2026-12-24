"""Razorpay subscriptions and lead packs.

A webhook is only a signal. It names a subscription or a payment link; this module then asks Razorpay for its real state and applies that.
So repeated, late or out-of-order webhooks cannot change a plan wrongly, and a daily sync repairs any that never arrived.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.core.plans import LEAD_PACKS, PLAN_CATALOG_VERSION, RAZORPAY_PLAN_ENV_KEYS, catalog_snapshot, normalize_plan, plan_rank
from app.integrations.prod.notifications import notify_sync
from app.integrations.prod.plan_change import period_ts, plan_change
from app.memory.supabase_client import get_supabase

_log = logging.getLogger("lead_engine.billing")
# Razorpay's state in the words the rest of Acelune uses. "active" means that the first charge succeeded.
STATUS = {"active": "active", "pending": "past_due", "halted": "unpaid", "cancelled": "canceled", "completed": "canceled", "expired": "canceled", "paused": "paused"}
LIVE = {"active", "trialing", "past_due", "paused"}
CYCLES = {"monthly": 120, "annual": 10}  # ten years; Razorpay requires a number


class RazorpayError(RuntimeError):
    """Razorpay refused the request or could not be reached."""


def configured() -> bool:
    return bool(os.getenv("RAZORPAY_KEY_ID", "").strip() and os.getenv("RAZORPAY_KEY_SECRET", "").strip())


def _call(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    base = "https://api.razorpay.com"
    # Test hook, like STRIPE_API_BASE: ignored in production and staging.
    if os.getenv("ENVIRONMENT", "development").lower() not in {"production", "prod", "staging"}:
        base = os.getenv("RAZORPAY_API_BASE", "").strip().rstrip("/") or base
    try:
        r = httpx.request(method, f"{base}/v1/{path}", auth=(os.getenv("RAZORPAY_KEY_ID", "").strip(), os.getenv("RAZORPAY_KEY_SECRET", "").strip()), timeout=10, **kwargs)
    except httpx.HTTPError as exc:
        raise RazorpayError(type(exc).__name__) from exc
    if r.status_code >= 400:
        _log.warning("razorpay %s %s -> %s", method, path.split("/")[0].split("?")[0], r.status_code)
        raise RazorpayError(f"status_{r.status_code}")
    return r.json()


def plan_id(plan: str, interval: str) -> str:
    return os.getenv(RAZORPAY_PLAN_ENV_KEYS.get((plan, interval), ""), "").strip()


def _plan_for(razorpay_plan_id: str) -> tuple[str | None, str | None]:
    return next((key for key in RAZORPAY_PLAN_ENV_KEYS if razorpay_plan_id and plan_id(*key) == razorpay_plan_id), (None, None))


def create_subscription(tenant_id: str, plan: str, interval: str) -> dict[str, Any]:
    return _remember(tenant_id, _call("POST", "subscriptions", json={
        "plan_id": plan_id(plan, interval), "total_count": CYCLES[interval], "customer_notify": True,
        "expire_by": int(time.time()) + 86400, "notes": {"tenant_id": tenant_id}}))


def _remember(tenant_id: str, page: dict[str, Any]) -> dict[str, Any]:
    """Saved before the customer sees the page, so the sync job can find a payment whose webhook got lost."""
    get_supabase().table("billing_checkouts").insert({"payment_ref": page["id"], "tenant_id": tenant_id}).execute()
    return page


def currency() -> str:
    return "USD" if os.getenv("RAZORPAY_CURRENCY", "INR").strip().upper() == "USD" else "INR"


def create_pack_link(tenant_id: str, pack: str, return_url: str) -> dict[str, Any]:
    spec, cur = LEAD_PACKS[pack], currency()
    return _remember(tenant_id, _call("POST", "payment_links", json={
        "amount": spec[cur] * 100, "currency": cur, "description": f"Acelune: {spec['name']}", "reference_id": uuid.uuid4().hex,
        "callback_url": return_url, "callback_method": "get", "expire_by": int(time.time()) + 86400,
        "notes": {"tenant_id": tenant_id, "kind": spec["kind"], "leads": str(spec["leads"])}}))


def cancel(subscription_id: str, at_period_end: bool) -> str:
    return str(_call("POST", f"subscriptions/{subscription_id}/cancel", json={"cancel_at_cycle_end": at_period_end}).get("status") or "")


def invoices(subscription_id: str) -> list[dict[str, Any]]:
    items = _call("GET", "invoices", params={"subscription_id": subscription_id}).get("items") or []
    return [{"id": i.get("id"), "number": i.get("invoice_number"), "status": i.get("status"), "amount": (i.get("amount") or 0) / 100, "currency": i.get("currency"),
             "created_at": _iso(i.get("paid_at") or i.get("issued_at") or i.get("created_at")), "url": i.get("short_url")} for i in items if i.get("status") != "draft"]


def signature_ok(body: bytes, signature: str) -> bool:
    secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
    return bool(secret) and hmac.compare_digest(hmac.new(secret.encode(), body, hashlib.sha256).hexdigest().encode(), signature.encode())


def handle_event(event: dict[str, Any]) -> str:
    payload = event.get("payload") or {}
    name = str(event.get("event") or "")

    def entity_id(kind: str, prefix: str) -> str:
        value = str(((payload.get(kind) or {}).get("entity") or {}).get("id") or "")
        return value if re.fullmatch(prefix + r"_[A-Za-z0-9]+", value) else ""

    if name.startswith("subscription.") and (sid := entity_id("subscription", "sub")):
        return sync_subscription(sid)
    if name == "payment_link.paid" and (link := entity_id("payment_link", "plink")):
        return grant_pack(link)
    return "ignored"


def _iso(ts: Any) -> str | None:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat() if ts else None


def sync_subscription(subscription_id: str) -> str:
    """Apply the state that Razorpay reports now. Safe to repeat."""
    seen_at = int(time.time())
    sub = _call("GET", f"subscriptions/{subscription_id}")
    status = STATUS.get(str(sub.get("status") or ""))
    sb = get_supabase()
    columns = "id,plan,billing_status,billing_interval,leads_per_month_limit,list_leads_per_month_limit,billing_grace_until,stripe_current_period_start,razorpay_subscription_id"
    rows = sb.table("tenants").select(columns).eq("razorpay_subscription_id", subscription_id).limit(1).execute().data or []
    adopted = not rows
    if adopted:
        tenant_id = str((sub.get("notes") or {}).get("tenant_id") or "") if isinstance(sub.get("notes"), dict) else ""
        rows = sb.table("tenants").select(columns).eq("id", tenant_id).limit(1).execute().data or [] if tenant_id else []
        # Only a paid subscription may replace the one a workspace has. An old one that ends must not touch the new one.
        if not rows or status != "active":
            return "ignored"
    if not status:  # created or authenticated: not paid yet
        return "ignored"
    tenant = rows[0]
    plan, interval = _plan_for(str(sub.get("plan_id") or ""))
    if status == "active" and not plan:
        _log.error("razorpay subscription uses a plan id that is not in the settings")
        raise RazorpayError("unknown_plan_id")
    if adopted:
        previous, current = tenant.get("razorpay_subscription_id"), normalize_plan(tenant.get("plan"))
        if previous and current != "free" and tenant.get("billing_status") in LIVE and (plan_rank(plan), interval != tenant.get("billing_interval")) <= (plan_rank(current), False):
            return _not_wanted(tenant["id"], subscription_id)
        if previous:
            _stop(previous)
        sb.table("billing_checkouts").update({"state": "paid"}).eq("payment_ref", subscription_id).execute()
    if sub.get("status") == "halted" and normalize_plan(tenant.get("plan")) != "free" and _in_grace(tenant.get("billing_grace_until")):
        status = "past_due"  # Razorpay stopped trying, but the customer still has the promised days
    start, end = _iso(sub.get("current_start")), _iso(sub.get("current_end"))
    new_cycle = adopted or int(sub.get("current_start") or 0) > period_ts(tenant.get("stripe_current_period_start"))
    changes = plan_change(tenant, plan or str(tenant.get("plan")), status, new_cycle=new_cycle, interval=interval, period_start=start, period_end=end)
    updates = {"billing_status": status, "razorpay_subscription_id": subscription_id, "stripe_event_created": seen_at, **changes,
               "billing_catalog_version": PLAN_CATALOG_VERSION, "billing_plan_snapshot": catalog_snapshot(changes.get("plan") or tenant.get("plan"), interval),
               "payment_method_state": "present" if status == "active" else "unknown"}
    if interval:
        updates["billing_interval"] = interval
    if start and end:  # these two columns hold the paid period of either provider
        updates.update({"stripe_current_period_start": start, "stripe_current_period_end": end})
    if adopted or status == "canceled":
        updates["billing_cancel_at_period_end"] = False
    # A newer state that was already saved wins.
    change = sb.table("tenants").update(updates).eq("id", tenant["id"]).lte("stripe_event_created", seen_at)
    if not adopted:  # another subscription may have taken over since the row was read
        change = change.eq("razorpay_subscription_id", subscription_id)
    done = change.execute().data
    return status if done else "stale"


def _in_grace(until: Any) -> bool:
    return not until or period_ts(until) > time.time()


def _stop(subscription_id: str) -> None:
    """End a subscription so that nobody is charged twice."""
    try:
        cancel(subscription_id, at_period_end=False)
    except RazorpayError:
        if str(_call("GET", f"subscriptions/{subscription_id}").get("status")) not in {"cancelled", "completed", "expired"}:
            raise


def _not_wanted(tenant_id: str, subscription_id: str) -> str:
    """Paid from an old tab: the workspace already has this plan or a bigger one. Keep that, end the new one, ask an operator to refund."""
    get_supabase().table("billing_checkouts").upsert({"payment_ref": subscription_id, "tenant_id": tenant_id, "state": "refund"}).execute()
    notify_sync(scope="admin", kind="billing.refund_needed", severity="critical", tenant_id=tenant_id, title="Refund a double payment",
                body=f"A customer paid for a second subscription. It was cancelled; refund its payment in the Razorpay dashboard: {subscription_id}")
    _stop(subscription_id)
    return "refund_needed"


def grant_pack(link_id: str) -> str:
    link = _call("GET", f"payment_links/{link_id}")
    notes = link.get("notes") if isinstance(link.get("notes"), dict) else {}
    if link.get("status") != "paid" or not notes.get("tenant_id") or notes.get("kind") not in {"list", "verified"}:
        return "ignored"
    added = get_supabase().rpc("leadx_add_lead_pack", {
        "p_tenant_id": notes["tenant_id"], "p_payment_ref": link_id, "p_kind": notes["kind"], "p_leads": int(notes["leads"]),
        "p_amount": int(link.get("amount") or 0), "p_currency": str(link.get("currency") or "")}).execute().data
    return "granted" if added else "duplicate"


def sync_due() -> dict[str, int]:
    """Repair missed webhooks: payment pages opened in the last 3 days, paid periods that ended, and late payments."""
    if not configured():
        return {"checked": 0, "failed": 0}
    sb, now = get_supabase(), datetime.now(timezone.utc)
    opened = (sb.table("billing_checkouts").select("payment_ref").eq("state", "open").gt("created_at", (now - timedelta(days=3)).isoformat())
              .order("created_at", desc=True).limit(500).execute().data or [])
    ended = (sb.table("tenants").select("razorpay_subscription_id").not_.is_("razorpay_subscription_id", "null").neq("plan", "free")
             .or_(f"stripe_current_period_end.lt.{(now - timedelta(hours=1)).isoformat()},billing_status.eq.past_due").order("stripe_event_created").limit(500).execute().data or [])
    refs = [r["payment_ref"] for r in opened] + [r["razorpay_subscription_id"] for r in ended]
    failed = 0
    for ref in refs:
        try:
            grant_pack(ref) if ref.startswith("plink_") else sync_subscription(ref)
        except Exception as exc:
            failed += 1
            _log.warning("razorpay sync failed: %s", type(exc).__name__)
    return {"checked": len(refs), "failed": failed}


def packs() -> list[dict[str, Any]]:
    cur = currency()
    return [{"key": key, "name": spec["name"], "kind": spec["kind"], "leads": spec["leads"], "price": spec[cur], "currency": cur} for key, spec in LEAD_PACKS.items()]


