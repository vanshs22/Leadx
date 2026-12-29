"""Self-serve sample leads on signup.

Returns a small deterministic sample so new users see value immediately.
Real discovery still runs in the background for full orders.
"""
from __future__ import annotations

from typing import Any


def sample_for(industry: str, location: str, count: int = 50) -> list[dict[str, Any]]:
    """Placeholder samples. Replace with a call to discover_leads in production."""
    out = []
    for i in range(min(count, 50)):
        out.append({
            "name": f"Sample {industry.title()} {i+1}",
            "city": location.split(",")[0].strip() if location else "",
            "industry": industry,
            "source": "sample",
            "note": "Replace with real discovery result",
        })
    return out
