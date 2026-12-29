"""Canonical LeadX SaaS plan definitions.

All application plan decisions flow through this module. Legacy names are
accepted only for backwards-compatible reads/migrations and are normalized to
one of the current commercial plans.
"""
from __future__ import annotations
from typing import Any

# Prices are USD a month (annual: a month, billed yearly) and crypto charges them; for a card, the price id at Stripe or Razorpay is what is charged.
# leads_per_month: verified leads (website read, contacts checked, scored). list_leads_per_month: list leads from open data (bulk orders).
# proven_leads_per_month: verified leads with a dated proof that they need what the customer sells (also in leadx_plan_proven in the database).
# The keys starter and growth are shown as Direct and Enriched.
PLANS: dict[str, dict[str, Any]] = {
    "free": {
        "name": "Free", "price_monthly": 0, "price_annual": 0, "leads_per_month": 10, "list_leads_per_month": 100, "proven_leads_per_month": 3, "max_children": 0,
        "allow_tier_b": False, "exclusive_leads": False, "research_runs": 10,
        "stripe_env_keys": {},
    },
    "starter": {
        "name": "Direct", "price_monthly": 19, "price_annual": 15, "leads_per_month": 25, "list_leads_per_month": 5000, "proven_leads_per_month": 3, "max_children": 0,
        "allow_tier_b": False, "exclusive_leads": False, "research_runs": 50,
        "stripe_env_keys": {"monthly": "STRIPE_PRICE_STARTER_MONTHLY", "annual": "STRIPE_PRICE_STARTER_ANNUAL"},
    },
    "growth": {
        "name": "Enriched", "price_monthly": 79, "price_annual": 63, "leads_per_month": 1000, "list_leads_per_month": 5000, "proven_leads_per_month": 10, "max_children": 5,
        "allow_tier_b": True, "exclusive_leads": True, "research_runs": 300,
        "stripe_env_keys": {"monthly": "STRIPE_PRICE_GROWTH_MONTHLY", "annual": "STRIPE_PRICE_GROWTH_ANNUAL"},
    },
    "proven": {
        "name": "Proven", "price_monthly": 249, "price_annual": 199, "leads_per_month": 1000, "list_leads_per_month": 10000, "proven_leads_per_month": 400, "max_children": 5,
        "allow_tier_b": True, "exclusive_leads": True, "research_runs": 600,
        "stripe_env_keys": {"monthly": "STRIPE_PRICE_PROVEN_MONTHLY", "annual": "STRIPE_PRICE_PROVEN_ANNUAL"},
    },
    "agency": {
        "name": "Agency", "price_monthly": 699, "price_annual": 559, "leads_per_month": 4000, "list_leads_per_month": 50000, "proven_leads_per_month": 1500, "max_children": 25,
        "allow_tier_b": True, "exclusive_leads": True, "research_runs": 1500,
        "stripe_env_keys": {"monthly": "STRIPE_PRICE_AGENCY_MONTHLY", "annual": "STRIPE_PRICE_AGENCY_ANNUAL"},
    },
    # Verified requests of this plan wait for an operator, who runs and reviews them.
    "managed": {
        "name": "Managed", "price_monthly": 999, "price_annual": 799, "leads_per_month": 1000, "list_leads_per_month": 10000, "proven_leads_per_month": 400, "max_children": 0,
        "allow_tier_b": True, "exclusive_leads": True, "research_runs": 1500, "operator_reviewed": True,
        "stripe_env_keys": {"monthly": "STRIPE_PRICE_MANAGED_MONTHLY", "annual": "STRIPE_PRICE_MANAGED_ANNUAL"},
    },
}

# One-time packs. Unused pack leads stay until they are used. INR is what an Indian account charges by default.
LEAD_PACKS: dict[str, dict[str, Any]] = {
    "list_5000": {"name": "5,000 list leads", "kind": "list", "leads": 5000, "USD": 25, "INR": 1999},
    "verified_100": {"name": "100 verified leads", "kind": "verified", "leads": 100, "USD": 15, "INR": 1249},
    "verified_500": {"name": "500 verified leads", "kind": "verified", "leads": 500, "USD": 65, "INR": 5499},
    "proven_100": {"name": "100 proven leads", "kind": "proven", "leads": 100, "USD": 99, "INR": 8299},
    "proven_500": {"name": "500 proven leads", "kind": "proven", "leads": 500, "USD": 399, "INR": 33499},
}

LEGACY_PLAN_ALIASES = {"premium": "agency", "enterprise": "agency"}
PLAN_RANK = {"free": 0, "starter": 1, "growth": 2, "proven": 3, "agency": 4, "managed": 5}
# This version identifies the catalog used to display and enforce entitlements.
# Price IDs remain environment values; the catalog never invents customer-facing
# prices when a Stripe mapping is pending.
PLAN_CATALOG_VERSION = "2026-12-30.v3"
PLAN_CATALOG_STATUS = "active"
PLAN_LIMITS = {k: int(v["leads_per_month"]) for k, v in PLANS.items()}
PLAN_ENV_KEYS = {(plan, interval): env for plan, spec in PLANS.items() for interval, env in spec["stripe_env_keys"].items()}
RAZORPAY_PLAN_ENV_KEYS = {key: env.replace("STRIPE_PRICE_", "RAZORPAY_PLAN_") for key, env in PLAN_ENV_KEYS.items()}


def catalog_snapshot(value: str | None, interval: str | None = None, price_id: str | None = None) -> dict[str, Any]:
    """Return the one versioned entitlement contract used by API and workers."""
    plan = normalize_plan(value)
    normalized_interval = str(interval or "").strip().lower() or None
    return {
        "catalog_version": PLAN_CATALOG_VERSION,
        "status": PLAN_CATALOG_STATUS,
        "plan": plan,
        "name": PLANS[plan]["name"],
        "interval": normalized_interval,
        "limits": {"leads_per_month": plan_limit(plan), "list_leads_per_month": list_limit(plan), "proven_leads_per_month": proven_limit(plan), "research_runs": int(PLANS[plan]["research_runs"])},
        "features": {
            "max_children": int(PLANS[plan]["max_children"]),
            "allow_tier_b": bool(PLANS[plan]["allow_tier_b"]),
            "exclusive_leads": bool(PLANS[plan].get("exclusive_leads", False)),
        },
        "stripe_price_id": str(price_id).strip() if price_id else None,
        "price_state": "configured" if price_id else ("pending" if normalized_interval else "not_required"),
    }


def entitlement_from_snapshot(value: str | None, snapshot: Any = None) -> dict[str, Any]:
    """Use a valid tenant snapshot without trusting mutable legacy limits."""
    if isinstance(snapshot, dict) and snapshot.get("catalog_version") and snapshot.get("plan"):
        plan = normalize_plan(snapshot.get("plan"))
        return catalog_snapshot(plan, snapshot.get("interval"), snapshot.get("stripe_price_id"))
    return catalog_snapshot(value)


def normalize_plan(value: str | None, default: str = "free") -> str:
    key = str(value or "").strip().lower()
    if key in PLANS:
        return key
    return LEGACY_PLAN_ALIASES.get(key, default if default in PLANS else "free")


def plan_spec(value: str | None) -> dict[str, Any]:
    return PLANS[normalize_plan(value)]


def plan_limit(value: str | None) -> int:
    return int(plan_spec(value)["leads_per_month"])


def list_limit(value: str | None) -> int:
    return int(plan_spec(value)["list_leads_per_month"])


def proven_limit(value: str | None) -> int:
    return int(plan_spec(value)["proven_leads_per_month"])


def needs_proof_by_default(value: str | None) -> bool:
    """Whether a new audience asks for proven leads when the customer did not choose."""
    return proven_limit(value) >= 100


def wants_proof(value: str | None, chosen: bool | None) -> bool:
    """The customer's choice, else what the plan is for."""
    return needs_proof_by_default(value) if chosen is None else chosen


def plan_rank(value: str | None) -> int:
    return PLAN_RANK[normalize_plan(value)]


def exclusive_leads_entitled(value: str | None, settings: dict[str, Any] | None = None) -> bool:
    """Return whether a tenant may explicitly buy/use competitive exclusivity.

    Exclusivity is an opt-in product capability, never an accidental default.
    A tenant-level add-on can grant it without changing the base plan.
    """
    cfg = settings if isinstance(settings, dict) else {}
    for key in ("exclusive_leads", "exclusivity_addon", "exclusive_lead_addon"):
        if cfg.get(key) is True:
            return True
    feature_flags = cfg.get("feature_flags")
    if isinstance(feature_flags, dict) and feature_flags.get("exclusive_leads") is True:
        return True
    return bool(plan_spec(value).get("exclusive_leads", False))


def public_plans() -> list[dict[str, Any]]:
    return [
        {"key": key, "name": spec["name"], "leads_per_month": spec["leads_per_month"],
         "list_leads_per_month": spec["list_leads_per_month"], "proven_leads_per_month": spec["proven_leads_per_month"], "price_monthly": spec["price_monthly"], "price_annual": spec["price_annual"], "operator_reviewed": spec.get("operator_reviewed", False),
         "max_children": spec["max_children"], "allow_tier_b": spec["allow_tier_b"],
         "exclusive_leads": spec.get("exclusive_leads", False), "research_runs": spec["research_runs"],
         "catalog_version": PLAN_CATALOG_VERSION, "status": PLAN_CATALOG_STATUS,
         "billing_intervals": sorted(spec.get("stripe_env_keys", {}).keys()) or ["monthly"]}
        for key, spec in PLANS.items()
    ]
