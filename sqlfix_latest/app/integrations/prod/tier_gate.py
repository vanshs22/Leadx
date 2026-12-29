"""Highest-tier gate for paid fallback features.

Paid tools (Serper, Hunter, Apollo, etc.) run only when:
  - the tenant is on the highest tier (Managed / Agency), AND
  - a key is set, AND
  - free sources left a gap, AND
  - LEADX_PAID_FALLBACK is not "never".
"""
from __future__ import annotations

import os

from app.core.plans import normalize_plan

HIGHEST_TIERS = {"managed", "agency", "highest"}


def is_highest_tier(plan: str | None) -> bool:
    if not plan:
        return False
    key = str(plan).strip().lower()
    if key == "highest":
        return True
    return normalize_plan(key) in {"managed", "agency"}


def paid_allowed_for_tenant(plan: str | None, *, key_set: bool = True, gap: bool = True) -> tuple[bool, str]:
    """Return (allowed, reason). Highest tier + key + gap required."""
    mode = (os.getenv("LEADX_PAID_FALLBACK") or "auto").strip().lower()
    if mode == "never":
        return False, "paid_disabled"
    if not is_highest_tier(plan):
        return False, "tier_too_low"
    if not key_set:
        return False, "key_missing"
    if mode == "auto" and not gap:
        return False, "no_gap"
    return True, "allowed"
