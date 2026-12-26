"""Optional AI research agent (Claygent-style, evidence-grounded).

Uses public signals already on the lead plus optional web search.
Paid search (Serper) only for highest-tier tenants and only when free search
returned nothing. Never invents facts.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

from app.integrations.prod.research_notes import build_research_notes
from app.integrations.prod.tier_gate import paid_allowed_for_tenant

logger = logging.getLogger("lead_engine.research_agent")


def research_lead(lead: dict[str, Any], *, plan: str | None = None, queries: list[str] | None = None) -> dict[str, Any]:
    """Return structured research. Free notes always; paid search only if gated."""
    notes = build_research_notes(lead)
    questions = queries or [
        f"{lead.get('name') or ''} hiring",
        f"{lead.get('name') or ''} funding OR news",
        f"{lead.get('name') or ''} technology OR software",
    ]
    findings: list[dict] = []
    # Free path: notes only (no external call)
    findings.append({"source": "signals", "items": notes["notes"]})
    # Paid fallback only for highest tier and only if free notes are thin
    allowed, reason = paid_allowed_for_tenant(
        plan,
        key_set=bool(os.getenv("SERPER_API_KEY")),
        gap=len(notes["notes"]) < 2,
    )
    if allowed:
        try:
            from app.integrations.prod.web_search import serper_search
            # Caller must await in async context; this stub records the intent
            findings.append({"source": "serper_intent", "queries": questions[:2], "note": "call serper_search from async path"})
        except Exception as exc:
            logger.debug("research agent paid path skipped: %s", exc)
    return {
        "lead_id": lead.get("id") or lead.get("lead_id"),
        "findings": findings,
        "paid_used": allowed,
        "paid_reason": reason,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
