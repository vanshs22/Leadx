"""What a subscription state means for a workspace's plan and quotas. Stripe and Razorpay both go through here."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.plans import PLANS, PLAN_LIMITS, list_limit, normalize_plan, plan_limit, plan_rank, proven_limit

FREE = {"plan": "free", "leads_per_month_limit": PLAN_LIMITS["free"], "list_leads_per_month_limit": list_limit("free"), "allow_tier_b": False, "billing_grace_until": None}
NO_PENDING = {"pending_plan": None, "pending_leads_per_month_limit": None, "pending_list_leads_per_month_limit": None}
RENEW_DAYS = 5  # a card subscription may replace a crypto plan this close to its end; the first reminder is sent then too


def prorated_upgrade_limit(current_limit: int, new_limit: int, period_start: str | None, period_end: str | None) -> int:
    """Apply only the remaining-cycle share of an upgrade delta.

    Existing usage is preserved, so the new limit increases the remaining
    allowance without resetting the current month's consumption.
    """
    if new_limit <= current_limit or not period_end:
        return new_limit
    try:
        end = datetime.fromisoformat(str(period_end).replace("Z", "+00:00"))
        start = datetime.fromisoformat(str(period_start).replace("Z", "+00:00")) if period_start else None
        now = datetime.now(timezone.utc)
        if end <= now:
            return new_limit
        total_days = max(1.0, (end - start).total_seconds() / 86400.0) if start else 30.0
        remaining_days = max(0.0, (end - now).total_seconds() / 86400.0)
        delta = new_limit - current_limit
        return current_limit + max(1, int(round(delta * min(1.0, remaining_days / total_days))))
    except Exception:
        return new_limit


def period_ts(value: Any) -> int:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()) if value else 0
    except Exception:
        return 0


def crypto_time_left(tenant: dict[str, Any]) -> bool:
    """True while a card subscription must not replace the plan that was paid with crypto, because the paid time would be lost."""
    return period_ts(tenant.get("crypto_paid_until")) > datetime.now(timezone.utc).timestamp() + RENEW_DAYS * 86400


def plan_change(current: dict[str, Any], plan: str, status: str, *, new_cycle: bool, interval: str | None = None,
                period_start: str | None = None, period_end: str | None = None) -> dict[str, Any]:
    """Return the tenant columns to change. `status` uses Stripe's words."""
    updates: dict[str, Any] = {}
    current_plan = normalize_plan(current.get("plan"))
    if status in {"active", "trialing"} and plan in PLANS:
        if new_cycle and current.get("pending_plan"):
            plan = normalize_plan(current.get("pending_plan"))
        if plan == current_plan or plan_rank(plan) > plan_rank(current_plan) or new_cycle:
            updates["plan"] = plan
            if new_cycle:
                updates["leads_per_month_limit"] = plan_limit(plan)
                updates["list_leads_per_month_limit"] = list_limit(plan)
            elif plan != current_plan:  # a repeated event must not give the full month
                updates["list_leads_per_month_limit"] = prorated_upgrade_limit(int(current.get("list_leads_per_month_limit") or list_limit(current_plan)), list_limit(plan), period_start, period_end)
                updates["leads_per_month_limit"] = prorated_upgrade_limit(int(current.get("leads_per_month_limit") or plan_limit(current_plan)), plan_limit(plan), period_start, period_end)
            updates.update({"allow_tier_b": bool(PLANS[plan]["allow_tier_b"]), "billing_grace_until": None, **NO_PENDING})
        elif plan_rank(plan) < plan_rank(current_plan):
            updates.update({"pending_plan": plan, "pending_leads_per_month_limit": plan_limit(plan),
                            "pending_list_leads_per_month_limit": list_limit(plan), "pending_billing_interval": interval})
    elif status == "past_due":
        raw = current.get("billing_grace_until")
        grace = None
        if raw:
            try:
                grace = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                grace = None
        now = datetime.now(timezone.utc)
        if grace is None:
            updates["billing_grace_until"] = (now + timedelta(days=3)).isoformat()
        elif grace <= now:
            updates.update(FREE)
    elif status in {"paused", "incomplete", "incomplete_expired"}:
        pass  # the plan stays as it is; outreach is held by the billing status itself
    elif status in {"canceled", "unpaid"}:
        updates.update({**FREE, **NO_PENDING})
    if "plan" in updates and "proven_leads_per_month_limit" in current:  # NULL: what the plan gives. The rest of a paid month gives its share.
        updates["proven_leads_per_month_limit"] = None
        if not new_cycle and plan_rank(updates["plan"]) > plan_rank(current_plan):
            before = current["proven_leads_per_month_limit"]
            updates["proven_leads_per_month_limit"] = prorated_upgrade_limit(proven_limit(current_plan) if before is None else int(before), proven_limit(updates["plan"]), period_start, period_end)
        elif not new_cycle and updates["plan"] == current_plan:
            del updates["proven_leads_per_month_limit"]  # a repeated event must not give the full month
    return updates
