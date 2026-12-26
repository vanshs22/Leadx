"""Configurable enrichment waterfall with cost tracking.

Free sources first. Paid providers only for highest-tier tenants and only
when free sources left a gap. Does not replace the existing enricher.
"""
from __future__ import annotations

import os
from typing import Any

from app.integrations.prod.tier_gate import paid_allowed_for_tenant

FREE_STEPS = ("website_crawl", "public_pages", "pattern_email")
PAID_STEPS = ("serper", "hunter", "apollo")


def plan_waterfall(lead: dict[str, Any], *, plan: str | None = None) -> list[dict[str, Any]]:
    """Return ordered steps. Paid steps only if gated."""
    steps = [{"step": s, "cost": 0, "tier": "free"} for s in FREE_STEPS]
    has_email = bool(lead.get("email"))
    has_phone = bool(lead.get("phone") or lead.get("phone_e164"))
    gap = not (has_email and has_phone)
    for name in PAID_STEPS:
        key = f"{name.upper()}_API_KEY" if name != "serper" else "SERPER_API_KEY"
        allowed, reason = paid_allowed_for_tenant(plan, key_set=bool(os.getenv(key)), gap=gap)
        if allowed:
            steps.append({"step": name, "cost": 1, "tier": "paid", "reason": reason})
    return steps
