"""Customer billing and Stripe Checkout endpoints for LeadX SaaS plans."""
from __future__ import annotations

from app.services.aio import aexec, offload
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.middleware.auth import TenantContext, require_admin, require_tenant
from app.core.plans import (
    PLANS, PLAN_ENV_KEYS, LEAD_PACKS, normalize_plan,
    plan_rank, public_plans, PLAN_CATALOG_VERSION,
    catalog_snapshot, entitlement_from_snapshot,
)
from app.integrations.prod import nowpayments, razorpay
from app.integrations.prod.notifications import notify_sync
from app.integrations.prod.plan_change import RENEW_DAYS, crypto_time_left, period_ts, plan_change
from app.memory.supabase_client import get_supabase

_log = logging.getLogger("lead_engine.billing")
router = APIRouter(prefix="/billing", tags=["billing"])
public_router = APIRouter(prefix="/public", tags=["public-plans"])

@public_router.get("/plans")
def get_public_plans():
    return {"ok": True, "plans": public_plans()}


Method = Literal["razorpay", "stripe", "crypto"]


class CheckoutRequest(BaseModel):
    plan: str
    interval: str = "monthly"
    method: Method | None = None  # None: the provider of the current plan, else the default one


def _stripe():
    key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if not key:
        raise HTTPException(503, "Stripe payments are not configured yet.")
    import stripe
    stripe.api_key = key
    stripe.api_version = os.getenv("STRIPE_API_VERSION", "2024-06-20")
    # Test hook: point the SDK at a local Stripe stand-in. Ignored (and never applied) in production/staging.
    base = os.getenv("STRIPE_API_BASE", "").strip()
    if base and os.getenv("ENVIRONMENT", "development").lower() not in {"production", "prod", "staging"}:
        stripe.api_base = base.rstrip("/")
    return stripe


def _price_id(plan: str, interval: str) -> str:
    key = PLAN_ENV_KEYS.get((plan, interval))
    if not key:
        raise HTTPException(400, "Unsupported plan or billing interval.")
    value = os.getenv(key, "").strip()
    if not value:
        raise HTTPException(503, f"Stripe price is not configured for {plan} {interval}.")
    return value


def _plan_for_price(price_id: str) -> tuple[str | None, str | None]:
    """Resolve the authoritative SaaS plan from the Stripe price, not stale metadata."""
    pid = str(price_id or "").strip()
    if not pid:
        return None, None
    for (plan, interval), env_key in PLAN_ENV_KEYS.items():
        if pid == os.getenv(env_key, "").strip():
            return plan, interval
    return None, None


def _sb():
    return get_supabase()


def _billing_tenant(tenant_id: str) -> dict[str, Any] | None:
    """Read legacy billing columns first, then merge additive state if present."""
    columns = (
        "id,name,plan,leads_per_month_limit,stripe_customer_id,stripe_price_id,stripe_subscription_id,billing_status,billing_interval,"
        "billing_catalog_version,billing_plan_snapshot,payment_method_state,stripe_payment_method_id,billing_cancel_at_period_end,"
        "razorpay_subscription_id,stripe_current_period_end,crypto_paid_until"
    )
    try:
        base = (_sb().table("tenants").select(columns).eq("id", tenant_id).limit(1).execute().data or [])
    except Exception:
        # Compatibility with installations before the additive billing columns.
        base = (_sb().table("tenants").select(
            "id,name,plan,leads_per_month_limit,stripe_customer_id,stripe_price_id,stripe_subscription_id,billing_status,billing_interval"
        ).eq("id", tenant_id).limit(1).execute().data or [])
    if not base:
        return None
    return dict(base[0])


def _payment_method_state(row: dict[str, Any]) -> str:
    state = str(row.get("payment_method_state") or "").strip().lower()
    if state in {"present", "absent", "unknown", "pending"}:
        return state
    return "absent" if not row.get("stripe_customer_id") else "unknown"


def _live_provider(row: dict[str, Any]) -> str | None:
    """The provider that this workspace's paid plan comes from now, if any."""
    if normalize_plan(row.get("plan")) == "free" or str(row.get("billing_status") or "") not in razorpay.LIVE:
        return None
    if row.get("crypto_paid_until"):
        return "crypto"
    return "razorpay" if row.get("razorpay_subscription_id") else "stripe" if row.get("stripe_subscription_id") else None


def _provider() -> str:
    """Who takes a new payment: BILLING_PROVIDER, or the one that has keys. Stripe when neither has."""
    choice = os.getenv("BILLING_PROVIDER", "").strip().lower()
    if choice in {"stripe", "razorpay"}:
        return choice
    methods = _methods()
    return methods[0] if methods and "stripe" not in methods else "stripe"


def _methods() -> list[str]:
    """Ways to pay that have keys."""
    ready = {"razorpay": razorpay.configured(), "stripe": bool(os.getenv("STRIPE_SECRET_KEY", "").strip()), "crypto": nowpayments.configured()}
    return [name for name, on in ready.items() if on]


def _pack_method() -> str:
    """Razorpay sold the packs first, so it stays the default for them."""
    return (_methods() or ["razorpay"])[0]


def _lead_packs() -> list[dict[str, Any]]:
    """`price` is the default way to pay; `prices` has every way."""
    methods = _methods()
    if not methods:
        return []
    result = []
    for key, spec in LEAD_PACKS.items():
        prices = {m: {"price": spec[cur], "currency": cur} for m in methods for cur in [razorpay.currency() if m == "razorpay" else "USD"]}
        result.append({"key": key, "name": spec["name"], "kind": spec["kind"], "leads": spec["leads"], **prices[_pack_method()], "prices": prices})
    return result


@router.get("/status")
def billing_status(ctx: TenantContext = Depends(require_tenant)):
    row = _billing_tenant(ctx.tenant_id)
    if not row:
        raise HTTPException(404, "Workspace not found")
    entitlement = entitlement_from_snapshot(row.get("plan"), row.get("billing_plan_snapshot"))
    payment_state = _payment_method_state(row)
    result = {
        "ok": True,
        "plan": entitlement["plan"],
        "leads_per_month_limit": int(entitlement["limits"]["leads_per_month"]),  # what the plan offers; /crm/{tenant}/search-quota is what is left
        "stripe_configured": bool(os.getenv("STRIPE_SECRET_KEY")),
        "billing_status": row.get("billing_status") or "",
        "billing_interval": row.get("billing_interval") or "",
        "stripe_price_id": row.get("stripe_price_id") or "",
        "has_payment_method": payment_state == "present",
    }
    # Keep the old response shape for pre-authority rows with no provider
    # identity; richer state is exposed once a customer or snapshot exists.
    if row.get("stripe_customer_id") or any(key in row for key in ("billing_catalog_version", "billing_plan_snapshot", "payment_method_state")):
        result.update({
            "plan_name": entitlement["name"],
            "catalog_version": str(row.get("billing_catalog_version") or entitlement["catalog_version"]),
            "plan_status": entitlement["status"],
            "entitlement_source": "tenant_snapshot" if isinstance(row.get("billing_plan_snapshot"), dict) else "catalog",
            "payment_method_state": payment_state,
            "cancellation_state": "period_end" if row.get("billing_cancel_at_period_end") is True else "active",
        })
    if "razorpay_subscription_id" in row:
        live = _live_provider(row)
        result.update({
            "provider": live or _provider(), "subscribed": bool(live), "period_end": row.get("stripe_current_period_end"),
            "checkout_available": bool(_methods()), "methods": _methods(), "lead_packs": _lead_packs(),
        })
    return result


class PortalRequest(BaseModel):
    return_url: str | None = None


class CancellationRequest(BaseModel):
    immediate: bool = False
    confirm: bool = False


@router.post("/create-portal-session")
async def create_portal_session(body: PortalRequest, ctx: TenantContext = Depends(require_admin)):
    stripe = _stripe()
    row = _billing_tenant(ctx.tenant_id)
    customer = row.get("stripe_customer_id") if row else None
    if not customer:
        raise HTTPException(409, "A Stripe customer is not configured for this workspace.")
    wanted = str(body.return_url or "")
    return_url = wanted if wanted.startswith(_origin() + "/") else f"{_origin()}/settings/billing"  # never send the customer to another site
    try:
        session = stripe.billing_portal.Session.create(customer=customer, return_url=return_url)
    except Exception as exc:
        raise HTTPException(502, "Unable to create billing portal session") from exc
    return {"ok": True, "redirect_url": getattr(session, "url", None), "customer_configured": True}


@router.post("/cancel")
async def cancel_subscription(body: CancellationRequest, ctx: TenantContext = Depends(require_admin)):
    if body.immediate and not body.confirm:
        raise HTTPException(400, "Immediate cancellation requires explicit confirmation")
    row = _billing_tenant(ctx.tenant_id)
    if row and _live_provider(row) == "razorpay":
        return await offload(_cancel_razorpay, ctx.tenant_id, row["razorpay_subscription_id"], body.immediate)
    if row and _live_provider(row) == "crypto":
        raise HTTPException(409, "A crypto payment does not renew, so there is nothing to cancel. The plan ends by itself on the paid date.")
    stripe = _stripe()
    subscription = row.get("stripe_subscription_id") if row else None
    if not subscription:
        raise HTTPException(409, "No active Stripe subscription is configured for this workspace.")
    try:
        if body.immediate:
            result = stripe.Subscription.cancel(subscription)
            cancellation = "immediate"
        else:
            result = stripe.Subscription.modify(subscription, cancel_at_period_end=True)
            cancellation = "period_end"
    except Exception as exc:
        raise HTTPException(502, "Unable to update subscription cancellation") from exc
    provider_status = getattr(result, "status", None) or (result.get("status") if isinstance(result, dict) else "pending")
    updates = {"billing_cancel_at_period_end": not body.immediate, "billing_status": str(provider_status)}
    try:
        await aexec(_sb().table("tenants").update(updates).eq("id", ctx.tenant_id))
    except Exception:
        # Provider state remains authoritative even when an older local schema
        # cannot persist the additive cancellation projection.
        pass
    return {"ok": True, "cancellation": cancellation, "provider_status": str(provider_status)}


def _cancel_razorpay(tenant_id: str, subscription_id: str, immediate: bool) -> dict[str, Any]:
    try:
        status = razorpay.cancel(subscription_id, at_period_end=not immediate)
        if immediate:
            razorpay.sync_subscription(subscription_id)
        else:
            _sb().table("tenants").update({"billing_cancel_at_period_end": True}).eq("id", tenant_id).execute()
    except razorpay.RazorpayError as exc:
        raise HTTPException(502, "Unable to update subscription cancellation") from exc
    return {"ok": True, "cancellation": "immediate" if immediate else "period_end", "provider_status": status}


@router.get("/invoices")
def list_invoices(ctx: TenantContext = Depends(require_admin)):
    """Razorpay invoices and lead packs. Stripe shows its own in the customer portal."""
    row = _billing_tenant(ctx.tenant_id) or {}
    found: list[dict[str, Any]] = []
    if row.get("razorpay_subscription_id"):
        try:
            found = razorpay.invoices(row["razorpay_subscription_id"])
        except razorpay.RazorpayError as exc:
            raise HTTPException(502, "Unable to load invoices right now. Please try again.") from exc
    if "razorpay_subscription_id" in row:
        packs = _sb().table("lead_pack_purchases").select("payment_ref,kind,leads,amount,currency,created_at").eq("tenant_id", ctx.tenant_id).order("created_at", desc=True).limit(100).execute().data or []
        found += [{"id": p["payment_ref"], "number": f"{p['leads']:,} {p['kind']} leads", "status": "paid", "amount": p["amount"] / 100, "currency": p["currency"], "created_at": p["created_at"], "url": None} for p in packs]
    if "crypto_paid_until" in row:
        paid = _sb().table("crypto_payments").select("payment_ref,plan,billing_interval,amount,currency,paid_at").eq("tenant_id", ctx.tenant_id).eq("state", "paid").not_.is_("plan", "null").order("paid_at", desc=True).limit(100).execute().data or []
        found += [{"id": p["payment_ref"], "number": f"{PLANS[p['plan']]['name']} plan, 1 {'year' if p['billing_interval'] == 'annual' else 'month'} (crypto)", "status": "paid", "amount": p["amount"] / 100, "currency": p["currency"], "created_at": p["paid_at"], "url": None} for p in paid]
    return {"ok": True, "invoices": sorted(found, key=lambda i: str(i.get("created_at") or ""), reverse=True)}


class LeadPackRequest(BaseModel):
    pack: str
    method: Method | None = None


@router.post("/lead-pack")
def buy_lead_pack(body: LeadPackRequest, ctx: TenantContext = Depends(require_admin)):
    if body.pack not in LEAD_PACKS:
        raise HTTPException(400, "Unknown pack")
    method = body.method or _pack_method()
    if method not in _methods():
        raise HTTPException(503, "Lead packs are not available yet." if body.method is None else "This way to pay is not available yet.")
    if method == "crypto":
        return {"ok": True, "provider": "crypto", "redirect_url": _crypto_page(ctx.tenant_id, pack=body.pack)}
    if method == "stripe":
        return {"ok": True, "provider": "stripe", "redirect_url": _stripe_pack(ctx, body.pack)}
    try:
        link = razorpay.create_pack_link(ctx.tenant_id, body.pack, f"{_origin()}/settings/billing?pack=1")
    except razorpay.RazorpayError as exc:
        raise HTTPException(502, "Unable to start this payment right now. Please try again.") from exc
    return {"ok": True, "redirect_url": link.get("short_url")}


def _crypto_page(tenant_id: str, **bought: Any) -> str:
    try:
        return nowpayments.create_checkout(str(tenant_id), _origin(), **bought)
    except nowpayments.NowPaymentsError as exc:
        raise HTTPException(502, "Unable to start this payment right now. Please try again.") from exc


def _stripe_pack(ctx: TenantContext, pack: str) -> str:
    stripe, spec, row = _stripe(), LEAD_PACKS[pack], _billing_tenant(ctx.tenant_id) or {}
    metadata = {"tenant_id": str(ctx.tenant_id), "pack": pack, "kind": spec["kind"], "leads": str(spec["leads"])}
    params: dict[str, Any] = {
        "mode": "payment", "metadata": metadata,
        "line_items": [{"price_data": {"currency": "usd", "unit_amount": spec["USD"] * 100, "product_data": {"name": f"Acelune: {spec['name']}"}}, "quantity": 1}],
        "success_url": f"{_origin()}/settings/billing?pack=1", "cancel_url": f"{_origin()}/settings/billing"}
    if row.get("stripe_customer_id"):
        params["customer"] = row["stripe_customer_id"]
    elif ctx.email:
        params["customer_email"] = ctx.email
    try:
        return stripe.checkout.Session.create(**params).url
    except Exception as exc:
        _log.warning("pack checkout failed: %s", type(exc).__name__)
        raise HTTPException(502, "Unable to start this payment right now. Please try again.") from exc


def _grant_stripe_pack(session: dict[str, Any]) -> bool:
    """Add a pack once its money has arrived. A bank payment completes the session first and pays later, with its own event."""
    data = session.get("metadata") or {}
    if session.get("payment_status") != "paid" or not data.get("tenant_id") or data.get("kind") not in {"list", "verified"}:
        return False
    return bool(_sb().rpc("leadx_add_lead_pack", {
        "p_tenant_id": data["tenant_id"], "p_payment_ref": session["id"], "p_kind": data["kind"], "p_leads": int(data["leads"]),
        "p_amount": int(session.get("amount_total") or 0), "p_currency": str(session.get("currency") or "").upper()}).execute().data)


def _refused_before(subscription_id: str) -> bool:
    return bool(_sb().table("billing_checkouts").select("payment_ref").eq("payment_ref", subscription_id).eq("state", "refund").limit(1).execute().data)


def _refuse_stripe_subscription(tenant_id: str, subscription_id: str) -> None:
    """Paid from an old tab while time paid with crypto is left. Keep that, end the new one, ask an operator once to refund."""
    stripe = _stripe()
    first = _sb().table("billing_checkouts").upsert({"payment_ref": subscription_id, "tenant_id": tenant_id, "state": "refund"}, ignore_duplicates=True).execute().data
    if first:
        notify_sync(scope="admin", kind="billing.refund_needed", severity="critical", tenant_id=tenant_id, title="Refund a double payment",
                    body=f"A customer paid by card but already paid for a plan with crypto. The card subscription was cancelled; refund its payment in the Stripe dashboard: {subscription_id}")
    try:
        stripe.Subscription.cancel(subscription_id)
    except Exception:
        if stripe.Subscription.retrieve(subscription_id).status != "canceled":
            raise


def _origin() -> str:
    return str(os.getenv("APP_PUBLIC_URL") or "http://localhost:3000").rstrip("/")


def _crypto_checkout(row: dict[str, Any], plan: str, interval: str) -> dict[str, Any]:
    if _live_provider(row) == "crypto" and plan_rank(plan) < plan_rank(row.get("plan")):
        raise HTTPException(402, "You already paid for a bigger plan. Choose the smaller one after it ends.")
    return {"ok": True, "provider": "crypto", "redirect_url": _crypto_page(row["id"], plan=plan, interval=interval), "plan": plan, "interval": interval}


def _razorpay_checkout(row: dict[str, Any], plan: str, interval: str) -> dict[str, Any]:
    if not razorpay.configured():
        raise HTTPException(503, "Payments are not configured yet.")
    if not razorpay.plan_id(plan, interval):
        raise HTTPException(503, f"This plan is not configured for {interval} payment yet.")
    if _live_provider(row) in {"stripe", "razorpay"}:  # crypto does not renew: the last days are open to any card plan
        # A new Razorpay subscription is charged in full at once and ends the old one, so it only makes sense for a bigger plan.
        current = normalize_plan(row.get("plan"))
        if row.get("billing_status") == "past_due":
            raise HTTPException(402, "Your last payment did not go through. Use the link in the payment provider's message to change your card, then try again.")
        if plan == current and interval == row.get("billing_interval"):
            raise HTTPException(402, "You already have this plan.")
        if plan_rank(plan) < plan_rank(current):
            raise HTTPException(402, "To move to a smaller plan, cancel the current one in Settings, Billing. You keep it until the paid period ends, then choose the smaller plan.")
    try:
        sub = razorpay.create_subscription(str(row["id"]), plan, interval)
    except razorpay.RazorpayError as exc:
        raise HTTPException(502, "Unable to create a checkout session right now. Please try again.") from exc
    return {"ok": True, "provider": "razorpay", "redirect_url": sub.get("short_url"), "session_id": sub.get("id"), "plan": plan, "interval": interval}


@router.post("/create-checkout-session")
def create_checkout_session(body: CheckoutRequest, request: Request, ctx: TenantContext = Depends(require_admin)):
    plan = body.plan.strip().lower()
    interval = body.interval.strip().lower()
    if plan == "free":
        return {"ok": True, "free": True, "redirect_url": "/dashboard"}
    if plan not in PLANS or interval not in {"monthly", "annual"}:
        raise HTTPException(400, "Invalid plan selection")

    if body.method and body.method not in _methods():
        raise HTTPException(503, "This way to pay is not available yet.")
    if not body.method and _provider() == "stripe" and not razorpay.configured():
        _stripe()  # neither provider has keys: say so before anything else
    row = _billing_tenant(ctx.tenant_id)
    if not row:
        raise HTTPException(404, "Workspace not found")
    live = _live_provider(row)
    method = body.method or live or _provider()
    if live in {"stripe", "razorpay"} and method != live:
        raise HTTPException(402, "This workspace already has a card subscription. Cancel it in Settings, Billing and wait until it ends before you pay another way.")
    if live == "crypto" and method != "crypto" and crypto_time_left(row):
        raise HTTPException(402, f"This workspace already paid for its plan with crypto. You can move to a card in the last {RENEW_DAYS} days of the paid time.")
    if method == "crypto":
        return _crypto_checkout(row, plan, interval)
    if method == "razorpay":
        return _razorpay_checkout(row, plan, interval)

    stripe = _stripe()
    price_id = _price_id(plan, interval)
    origin = _origin()
    customer = row.get("stripe_customer_id")
    if live == "stripe" and customer:
        # A second checkout would start a second subscription and charge twice. Stripe's portal changes the one that exists.
        try:
            portal = stripe.billing_portal.Session.create(customer=customer, return_url=f"{origin}/settings/billing")
        except Exception as exc:
            raise HTTPException(502, "Unable to create billing portal session") from exc
        return {"ok": True, "provider": "stripe", "redirect_url": portal.url, "plan": plan, "interval": interval}
    params: dict[str, Any] = {
        "mode": "subscription",
        "line_items": [{"price": price_id, "quantity": 1}],
        "success_url": f"{origin}/checkout?success=1&plan={plan}",
        "cancel_url": f"{origin}/pricing?canceled=1",
        "allow_promotion_codes": True,
        "billing_address_collection": "auto",
        "metadata": {"tenant_id": str(ctx.tenant_id), "plan": plan, "interval": interval},
        "subscription_data": {"metadata": {"tenant_id": str(ctx.tenant_id), "plan": plan, "interval": interval}},
    }
    if customer:
        params["customer"] = customer
    elif ctx.email:
        params["customer_email"] = ctx.email
    trial_days = int(os.getenv("STRIPE_TRIAL_DAYS", "0") or 0)
    if trial_days > 0 and not customer:  # first checkout only: a workspace that has ever paid gets no second trial
        params["subscription_data"]["trial_period_days"] = min(trial_days, 30)

    try:
        session = stripe.checkout.Session.create(**params)
    except Exception as exc:
        _log.warning("checkout session failed: %s", type(exc).__name__)
        raise HTTPException(502, "Unable to create a checkout session right now. Please try again.") from exc
    return {"ok": True, "redirect_url": session.url, "session_id": session.id, "plan": plan, "interval": interval}


@router.post("/webhook/razorpay")
async def razorpay_webhook(request: Request):
    """Any failure answers 5xx, so Razorpay sends the event again (it retries for 24 hours)."""
    body = await request.body()
    if not os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip() or not razorpay.configured():
        raise HTTPException(503, "Razorpay webhook is not configured")
    if not razorpay.signature_ok(body, request.headers.get("x-razorpay-signature", "")):
        raise HTTPException(400, "Invalid Razorpay webhook signature")
    try:
        event = json.loads(body)
    except ValueError as exc:
        raise HTTPException(400, "Invalid Razorpay webhook payload") from exc
    try:
        result = await offload(razorpay.handle_event, event)
    except Exception as exc:
        _log.error("razorpay webhook failed: %s", type(exc).__name__)
        raise HTTPException(500, "Razorpay billing update failed") from exc
    return {"received": True, "result": result}


@router.post("/webhook/crypto")
async def crypto_webhook(request: Request):
    """NOWPayments messages. A failure answers 5xx, so the message is sent again."""
    if not nowpayments.configured():
        raise HTTPException(503, "Crypto webhook is not configured")
    message = nowpayments.read_ipn(await request.body(), request.headers.get("x-nowpayments-sig", ""))
    if message is None:
        raise HTTPException(400, "Invalid crypto webhook signature")
    try:
        result = await offload(nowpayments.apply_payment, str(message.get("payment_id") or ""))
    except Exception as exc:
        _log.error("crypto webhook failed: %s", type(exc).__name__)
        raise HTTPException(500, "Crypto billing update failed") from exc
    return {"received": True, "result": result}


@router.post("/webhook")
async def stripe_webhook(request: Request):
    """Apply Stripe state transitions with retry-safe event semantics.

    The durable webhook ledger is written *after* the tenant mutation succeeds.
    This is deliberate: if the DB update fails, Stripe must see a 5xx and retry;
    a pre-written ledger row would incorrectly turn the retry into a duplicate.
    """
    secret = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "Stripe webhook is not configured")
    stripe = _stripe()
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(payload, signature, secret)
    except Exception as exc:
        raise HTTPException(400, "Invalid Stripe webhook signature or payload") from exc

    event_id = str(event.get("id") or "").strip()
    event_type = str(event.get("type") or "")
    obj = event.get("data", {}).get("object", {}) or {}
    metadata = obj.get("metadata") or {}
    tenant_id = metadata.get("tenant_id")

    claimed_event = False
    if event_id:
        try:
            claim = await aexec(_sb().table("webhook_events").insert({
                "event_id": event_id, "source": "stripe",
                "metadata": {"type": event_type, "tenant_id": tenant_id, "status": "processing"},
                "processing_expires_at": (datetime.now(timezone.utc) + __import__('datetime').timedelta(minutes=10)).isoformat(),
            }))  # insert returns the representation by default; the old .select("id") raised AttributeError, so EVERY webhook got a 503
            claimed_event = bool(claim.data)
        except Exception as claim_exc:
            _log.info("webhook ledger claim not inserted (%s: %s); checking for an existing row", type(claim_exc).__name__, str(claim_exc)[:200])
            existing = (await aexec(_sb().table("webhook_events").select("event_id,processed_at,processing_expires_at").eq("event_id", event_id).limit(1))).data or []
            if existing:
                row = existing[0]
                if row.get("processed_at"):
                    return {"received": True, "type": event_type, "duplicate": True}
                expires = row.get("processing_expires_at")
                try:
                    expired = bool(expires) and datetime.fromisoformat(str(expires).replace("Z", "+00:00")) <= datetime.now(timezone.utc)
                except ValueError:
                    expired = True
                if expired:
                    await aexec(_sb().table("webhook_events").delete().eq("event_id", event_id).is_("processed_at", "null"))
                    return await stripe_webhook(request)
                raise HTTPException(409, "Stripe event is already being processed")
            raise HTTPException(503, "Stripe event ledger unavailable")

    async def finish_event() -> None:
        if event_id:
            await aexec(_sb().table("webhook_events").update({"processed_at": datetime.now(timezone.utc).isoformat(), "processing_expires_at": None, "metadata": {"type": event_type, "tenant_id": tenant_id, "status": "processed"}}).eq("event_id", event_id))

    async def release_event_on_failure() -> None:
        if event_id and claimed_event:
            try:
                await aexec(_sb().table("webhook_events").delete().eq("event_id", event_id))
            except Exception:
                import logging
                logging.getLogger("lead_engine.billing").critical("failed to release Stripe event claim=%s", event_id, exc_info=True)

    if event_type in {"checkout.session.completed", "checkout.session.async_payment_succeeded"} and obj.get("mode") == "payment":
        try:
            await offload(_grant_stripe_pack, obj)
        except Exception as exc:
            await release_event_on_failure()
            raise HTTPException(500, "Stripe lead pack update failed") from exc

    elif event_type == "checkout.session.completed":
        tenant_id = tenant_id or str(obj.get("client_reference_id") or "")
        subscription_id = obj.get("subscription")
        customer_id = obj.get("customer")
        if tenant_id:
            payment_status = str(obj.get("payment_status") or "").lower()
            payment_confirmed = payment_status in {"paid", "no_payment_required"}
            updates: dict[str, Any] = {
                "stripe_customer_id": customer_id,
                "stripe_subscription_id": subscription_id,
                "billing_status": "active" if payment_confirmed else "pending",
            }
            # Do not grant or change a paid plan from checkout metadata. The
            # subscription's actual Stripe Price ID is authoritative and will
            # arrive in customer.subscription.created/updated.
            if payment_confirmed:
                updates["billing_grace_until"] = None
            if metadata.get("interval"):
                updates["billing_interval"] = metadata["interval"]
            try:
                paid = (await aexec(_sb().table("tenants").select("crypto_paid_until").eq("id", tenant_id).limit(1))).data or []
                if paid and paid[0].get("crypto_paid_until"):  # the subscription event decides whether the card replaces the crypto plan
                    if crypto_time_left(paid[0]):
                        await finish_event()
                        return {"received": True, "type": event_type}
                    updates = {"stripe_customer_id": customer_id}
                updated = await aexec(_sb().table("tenants").update(updates).eq("id", tenant_id))
                if not updated.data:
                    raise RuntimeError("tenant billing update matched no workspace")
            except Exception as exc:
                await release_event_on_failure()
                raise HTTPException(500, "Stripe checkout billing update failed") from exc

    elif event_type in {"customer.subscription.updated", "customer.subscription.created", "customer.subscription.deleted"}:
        tenant_id = tenant_id or metadata.get("tenant_id")
        if not tenant_id:
            rows = (await aexec(_sb().table("tenants").select("id").eq("stripe_customer_id", obj.get("customer")).limit(1))).data or []
            tenant_id = rows[0]["id"] if rows else None
        if tenant_id:
            event_created = int(event.get("created") or 0)
            current_rows = (await aexec(_sb().table("tenants").select("plan,leads_per_month_limit,list_leads_per_month_limit,billing_grace_until,stripe_event_created,stripe_current_period_start,pending_plan,pending_leads_per_month_limit,crypto_paid_until").eq("id", tenant_id).limit(1))).data or []
            current = current_rows[0] if current_rows else {}
            if int(current.get("stripe_event_created") or 0) > event_created:
                await release_event_on_failure()
                return {"received": True, "type": event_type, "stale": True}
            status = str(obj.get("status") or ("canceled" if event_type.endswith("deleted") else "")).lower()
            if current.get("crypto_paid_until") and status not in {"active", "trialing"}:
                await finish_event()  # an old card subscription that ends must not touch time that was paid with crypto
                return {"received": True, "type": event_type, "stale": True}
            if current.get("crypto_paid_until"):
                try:
                    refuse = crypto_time_left(current) or await offload(_refused_before, str(obj.get("id")))
                    if refuse:
                        await offload(_refuse_stripe_subscription, tenant_id, str(obj.get("id")))
                except Exception as exc:
                    await release_event_on_failure()
                    raise HTTPException(500, "Stripe subscription could not be refused") from exc
                if refuse:
                    await finish_event()
                    return {"received": True, "type": event_type, "result": "refund_needed"}
            updates: dict[str, Any] = {"billing_status": status, "stripe_subscription_id": obj.get("id"), "stripe_event_created": event_created}
            items = ((obj.get("items") or {}).get("data") or [])
            price_plan = None; price_interval = None
            if items:
                item = items[0]; updates["stripe_subscription_item_id"] = item.get("id")
                price = item.get("price") or {}; price_id = price.get("id")
                updates["stripe_price_id"] = price_id
                price_plan, price_interval = _plan_for_price(str(price_id or ""))
                recurring = price.get("recurring") or {}
                if recurring.get("interval"):
                    updates["billing_interval"] = "annual" if recurring.get("interval") == "year" else "monthly"
                elif price_interval:
                    updates["billing_interval"] = price_interval
            if obj.get("current_period_start") is not None:
                updates["stripe_current_period_start"] = datetime.fromtimestamp(int(obj["current_period_start"]), tz=timezone.utc).isoformat()
            if obj.get("current_period_end") is not None:
                updates["stripe_current_period_end"] = datetime.fromtimestamp(int(obj["current_period_end"]), tz=timezone.utc).isoformat()

            plan = normalize_plan(price_plan or metadata.get("plan")) if (price_plan or metadata.get("plan")) else normalize_plan(current.get("plan"))
            new_cycle = int(obj.get("current_period_start") or 0) > period_ts(current.get("stripe_current_period_start"))
            updates.update(plan_change(current, plan, status, new_cycle=new_cycle, interval=price_interval or updates.get("billing_interval"),
                                       period_start=updates.get("stripe_current_period_start"), period_end=updates.get("stripe_current_period_end")))
            # Persist the exact catalog contract when the additive columns exist;
            # the retry below keeps old tenant schemas compatible.
            updates["billing_catalog_version"] = PLAN_CATALOG_VERSION
            updates["billing_plan_snapshot"] = catalog_snapshot(updates.get("plan") or current.get("plan"), price_interval or updates.get("billing_interval"), updates.get("stripe_price_id"))
            if status in {"active", "trialing"}:
                updates["crypto_paid_until"] = None
                updates["razorpay_subscription_id"] = None  # the workspace pays through Stripe now; an old Razorpay id must not end this plan
            if "cancel_at_period_end" in obj:
                updates["billing_cancel_at_period_end"] = bool(obj["cancel_at_period_end"])
            if "default_payment_method" in obj:
                updates["payment_method_state"] = "present" if obj.get("default_payment_method") else "absent"
            try:
                updated = await aexec(_sb().table("tenants").update(updates).eq("id", tenant_id))
                if not updated.data:
                    raise RuntimeError("tenant subscription update matched no workspace")
            except Exception as exc:
                # Older schemas can still reconcile provider state through the
                # legacy columns. Never fail a valid webhook only on projections.
                compatible_updates = dict(updates)
                for optional in ("billing_catalog_version", "billing_plan_snapshot", "payment_method_state", "billing_cancel_at_period_end", "list_leads_per_month_limit", "pending_list_leads_per_month_limit"):
                    compatible_updates.pop(optional, None)
                try:
                    updated = await aexec(_sb().table("tenants").update(compatible_updates).eq("id", tenant_id))
                    if not updated.data:
                        raise RuntimeError("tenant subscription update matched no workspace")
                except Exception:
                    await release_event_on_failure()
                    raise HTTPException(500, "Stripe subscription billing update failed") from exc

    elif event_type == "invoice.payment_failed":
        tenant_id = tenant_id or metadata.get("tenant_id")
        if not tenant_id:
            rows = (await aexec(_sb().table("tenants").select("id").eq("stripe_customer_id", obj.get("customer")).limit(1))).data or []
            tenant_id = rows[0]["id"] if rows else None
        if tenant_id:
            event_created = int(event.get("created") or 0)
            current = (await aexec(_sb().table("tenants").select("stripe_event_created,crypto_paid_until").eq("id", tenant_id).limit(1))).data or []
            if current and (current[0].get("crypto_paid_until") or int(current[0].get("stripe_event_created") or 0) > event_created):
                await release_event_on_failure()
                return {"received": True, "type": event_type, "stale": True}
            updates = {"billing_status": "past_due", "stripe_event_created": event_created}
            try:
                updated = await aexec(_sb().table("tenants").update(updates).eq("id", tenant_id))
                if not updated.data:
                    raise RuntimeError("tenant payment-failure update matched no workspace")
            except Exception as exc:
                await release_event_on_failure()
                raise HTTPException(500, "Stripe payment-failure update failed") from exc

    elif event_type in {"charge.refunded", "charge.dispute.created"}:
        customer = obj.get("customer")
        rows = (await aexec(_sb().table("tenants").select("id").eq("stripe_customer_id", customer).limit(1))).data or []
        tenant_id = tenant_id or (rows[0]["id"] if rows else None)
        if tenant_id:
            event_created = int(event.get("created") or 0)
            current = (await aexec(_sb().table("tenants").select("stripe_event_created,crypto_paid_until").eq("id", tenant_id).limit(1))).data or []
            if current and int(current[0].get("stripe_event_created") or 0) > event_created:
                await release_event_on_failure()
                return {"received": True, "type": event_type, "stale": True}
            updates = {"billing_outbound_suspended": True, "stripe_event_created": event_created}
            if current and current[0].get("crypto_paid_until"):
                del updates["billing_outbound_suspended"]  # about a card payment; the crypto plan is still paid
            if event_type == "charge.refunded":
                updates["stripe_refund_at"] = datetime.now(timezone.utc).isoformat()
                updates["stripe_refund_amount_cents"] = int(obj.get("amount_refunded") or obj.get("amount") or 0)
            else:
                updates["stripe_dispute_status"] = str(obj.get("status") or "needs_response")
            try:
                updated = await aexec(_sb().table("tenants").update(updates).eq("id", tenant_id))
                if not updated.data:
                    raise RuntimeError("tenant refund/dispute update matched no workspace")
            except Exception as exc:
                await release_event_on_failure()
                raise HTTPException(500, "Stripe refund/dispute update failed") from exc

    else:
        # Unknown but valid Stripe event: record it so retries are idempotent.
        pass

    try:
        await finish_event()
    except Exception as exc:
        # Billing state is already authoritative; ledger-finalization failure is observable and retry-safe.
        import logging
        logging.getLogger("lead_engine.billing").error("Stripe ledger finalization failed event=%s: %s", event_id, exc, exc_info=True)
    return {"received": True, "type": event_type}

