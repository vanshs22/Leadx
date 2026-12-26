"""Optional AI research notes for high-value leads (Phase 2 starter).

Does not change existing discovery or enrichment paths. Callers opt in.
Stores structured notes from public signals already on the lead; never invents facts.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def build_research_notes(lead: dict[str, Any]) -> dict[str, Any]:
    """Deterministic notes from fields already on the lead. No external calls."""
    notes: list[str] = []
    if lead.get("has_booking") is False:
        notes.append("No online booking detected")
    if lead.get("google_rating") and float(lead.get("google_rating") or 0) < 4.0:
        notes.append(f"Google rating {lead.get('google_rating')} (below 4.0)")
    if lead.get("review_count") and int(lead.get("review_count") or 0) < 10:
        notes.append(f"Low review volume ({lead.get('review_count')})")
    if not lead.get("website"):
        notes.append("No website on file")
    if lead.get("owner_name"):
        notes.append(f"Owner known: {lead['owner_name']}")
    if lead.get("email"):
        notes.append("Email present")
    if lead.get("phone"):
        notes.append("Phone present")
    return {
        "lead_id": lead.get("id") or lead.get("lead_id"),
        "notes": notes[:6],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "research_notes_v1",
    }


def attach_research_notes(lead: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the lead with research_notes attached. Original unchanged."""
    out = dict(lead)
    out["research_notes"] = build_research_notes(lead)
    return out
