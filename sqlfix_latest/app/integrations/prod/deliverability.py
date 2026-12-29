"""Multi-inbox rotation and bounce/complaint pause (Instantly-style path).

Additive. Callers opt in. Does not change existing send paths.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("lead_engine.deliverability")

_inbox_index: dict[str, int] = {}
_paused: set[str] = set()


def rotate_inbox(tenant_id: str, inboxes: list[str]) -> str | None:
    """Round-robin next healthy inbox for this tenant."""
    healthy = [i for i in inboxes if i and i not in _paused]
    if not healthy:
        return None
    idx = _inbox_index.get(tenant_id, 0) % len(healthy)
    _inbox_index[tenant_id] = idx + 1
    return healthy[idx]


def record_bounce(inbox: str, *, hard: bool = False) -> None:
    if hard:
        _paused.add(inbox)
        logger.info("inbox paused after hard bounce: %s", inbox)


def record_complaint(inbox: str) -> None:
    _paused.add(inbox)
    logger.info("inbox paused after complaint: %s", inbox)


def is_paused(inbox: str) -> bool:
    return inbox in _paused


def health_summary(inboxes: list[str]) -> dict[str, Any]:
    return {
        "total": len(inboxes),
        "paused": sum(1 for i in inboxes if i in _paused),
        "active": sum(1 for i in inboxes if i not in _paused),
    }
