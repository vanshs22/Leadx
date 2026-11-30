"""Sales sample packs — Apollo free credits equivalent, but exclusive local quality."""
from __future__ import annotations

from app.services.aio import to_async
import logging
from typing import Any, Optional
from uuid import uuid4

from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.sample")


def category_patterns(vertical: str) -> list[str]:
    """Category fragments for a vertical: the typed word, its canonical industry, that industry's search terms and its stem.

    Leads store the industry string of the run that found them ("roofer", "lawn care service"), so matching only the typed
    word ("roofing") found nothing."""
    import re
    from app.integrations.prod.industry_terms import canonical, terms
    base = canonical(vertical)
    stem = re.sub(r"(ers|er|ing|s)$", "", base)
    raw = [vertical, base, *terms(vertical), stem if len(stem) >= 4 else ""]
    return sorted({re.sub(r"[^a-z0-9 ]+", "", x.lower()).strip() for x in raw if x and x.strip()} - {""})


@to_async
def build_sample_pack(
    *,
    vertical: str,
    geo: str,
    limit: int = 20,
    tenant_id: Optional[str] = None,
    min_score: int = 60,
) -> dict[str, Any]:
    """
    Pull top global leads for vertical/geo (or already assigned to tenant)
    for sales demos. Does not re-assign exclusivity.
    """
    sb = get_supabase()
    limit = max(5, min(limit, 50))

    query = (
        sb.table("leads_global")
        .select(
            "id, name, phone_e164, phone_normalized, website, city, state, address, "
            "google_rating, review_count, category, business_status"
        )
        .or_(",".join(f"category.ilike.*{p}*" for p in category_patterns(vertical)))
    )
    city = (geo or "").split(",")[0].strip()
    if city:
        query = query.ilike("city", city)  # "Dallas, TX" must match a lead whose city is "Dallas"
    leads = [l for l in (query.limit(200).execute().data or []) if str(l.get("business_status") or "").upper() != "CLOSED"]

    ids = [l["id"] for l in leads]
    scores = {r["lead_id"]: r for r in (sb.table("scores").select("lead_id, total_score, tier, pitch_line, intent_score").in_("lead_id", ids).execute().data or [])} if ids else {}
    enr = {r["lead_id"]: r for r in (sb.table("enrichment").select("lead_id, email, booking_platform, pitch_line, intent_score, owner_name").in_("lead_id", ids).execute().data or [])} if ids else {}

    enriched = []
    for lead in leads:
        sc, en = scores.get(lead["id"]), enr.get(lead["id"]) or {}
        score = int((sc or {}).get("total_score") or 0)
        if sc and score < min_score:
            continue
        enriched.append({
            **lead,
            "score": score if sc else None,
            "tier": (sc or {}).get("tier"),
            "email": en.get("email"),
            "booking_platform": en.get("booking_platform"),
            "pitch_line": en.get("pitch_line") or (sc or {}).get("pitch_line"),
            "intent_score": en.get("intent_score") or (sc or {}).get("intent_score"),
            "owner_name": en.get("owner_name"),
        })
    # Best first: scored leads by score, then ones with an email.
    enriched.sort(key=lambda r: (r["score"] is not None, r["score"] or 0, bool(r["email"])), reverse=True)
    enriched = enriched[:limit]

    pack_id = str(uuid4())
    try:
        sb.table("sample_packs").insert({
            "id": pack_id,
            "tenant_id": tenant_id,
            "vertical": vertical,
            "geo": geo,
            "lead_ids": [e["id"] for e in enriched],
            "meta": {"count": len(enriched), "min_score": min_score},
        }).execute()
    except Exception as e:
        logger.warning("sample_packs insert: %s", e)

    return {
        "pack_id": pack_id,
        "vertical": vertical,
        "geo": geo,
        "count": len(enriched),
        "leads": enriched,
    }
