"""Light CRM polish helpers: stages, bulk actions, simple reporting.

Additive wrappers. Existing CRM routes stay unchanged.
"""
from __future__ import annotations

from typing import Any

DEFAULT_STAGES = ["new", "contacted", "qualified", "proposal", "won", "lost"]


def next_stage(current: str) -> str:
    try:
        i = DEFAULT_STAGES.index(current)
        return DEFAULT_STAGES[min(i + 1, len(DEFAULT_STAGES) - 1)]
    except ValueError:
        return "new"


def bulk_stage(leads: list[dict], stage: str) -> list[dict]:
    return [{**l, "stage": stage} for l in leads]


def reply_stats(events: list[dict]) -> dict[str, Any]:
    total = len(events)
    replies = sum(1 for e in events if e.get("type") == "reply")
    positive = sum(1 for e in events if e.get("type") == "positive_reply")
    return {
        "total": total,
        "replies": replies,
        "positive": positive,
        "reply_rate": round(replies / total, 3) if total else 0,
        "positive_rate": round(positive / total, 3) if total else 0,
    }
