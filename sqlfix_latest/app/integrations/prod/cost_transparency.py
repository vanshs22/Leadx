"""Cost transparency for orders.

Estimates proxy usage and enrichment cost so users see spend before running.
"""
from __future__ import annotations

from typing import Any


def estimate(leads: int, *, use_proxy: bool = True, paid_enrich: bool = False) -> dict[str, Any]:
    proxy_calls = leads * 3 if use_proxy else 0
    enrich_credits = leads * 0.5 if paid_enrich else 0
    return {
        "leads": leads,
        "estimated_proxy_requests": proxy_calls,
        "estimated_paid_credits": round(enrich_credits, 1),
        "note": "Paid credits only apply on highest tier when free sources leave a gap.",
    }
