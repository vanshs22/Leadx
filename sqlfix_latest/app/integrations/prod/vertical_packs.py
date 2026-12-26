"""Pre-tuned vertical packs (dental, HVAC, restaurants, medspa, etc.).

Additive. Callers can pass a pack name to bias queries and scoring.
"""
from __future__ import annotations

from typing import Any

PACKS: dict[str, dict[str, Any]] = {
    "dental": {
        "queries": ["dentist", "dental clinic", "cosmetic dentist"],
        "boost": {"has_booking": 5, "review_count": 3},
    },
    "hvac": {
        "queries": ["hvac", "air conditioning", "heating contractor"],
        "boost": {"phone": 5},
    },
    "restaurant": {
        "queries": ["restaurant", "cafe", "diner"],
        "boost": {"google_rating": 4},
    },
    "medspa": {
        "queries": ["med spa", "medical spa", "aesthetics"],
        "boost": {"has_booking": 6},
    },
    "plumber": {
        "queries": ["plumber", "plumbing", "drain cleaning"],
        "boost": {"phone": 5},
    },
}


def get_pack(name: str) -> dict[str, Any]:
    return PACKS.get(name.strip().lower(), {"queries": [name], "boost": {}})
