"""Admin-only autonomous prospecting + personalized outbound campaigns.

A campaign owns the operator's daily budgets and connects:
ICP -> discovery -> quality gate -> AI per-lead copy -> sequence -> replies/opt-out.
Client discovery requests and client automations remain on their existing paths.
"""
from __future__ import annotations

from app.services.aio import aexec, offload, to_async
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.autonomous_campaigns")


class CampaignValidationError(ValueError):
    """Safe, stable validation failure for campaign control APIs."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _validate_sequence_binding(tenant_id: str, sequence_id: Optional[str]) -> None:
    if not sequence_id:
        return
    rows = (_sb().table("email_sequences").select("id,status,tenant_id")
            .eq("id", sequence_id).eq("tenant_id", tenant_id).limit(1).execute().data or [])
    if not rows or rows[0].get("status") != "active":
        raise CampaignValidationError("sequence_not_found_or_inactive")


def _validate_campaign_fields(fields: dict[str, Any], *, existing: Optional[dict] = None) -> dict[str, Any]:
    merged = {**(existing or {}), **fields}
    tenant_id = str(merged.get("tenant_id") or "").strip()
    if not tenant_id:
        raise CampaignValidationError("tenant_required")
    status = str(merged.get("status") or "draft")
    if status not in {"draft", "active", "paused", "completed", "error"}:
        raise CampaignValidationError("invalid_campaign_status")
    if int(merged.get("daily_new_lead_limit") or 25) < 1 or int(merged.get("daily_email_limit") or 25) < 1:
        raise CampaignValidationError("campaign_budget_required")
    # Campaigns are always strict about verified contactability.  Keep the
    # request field for compatibility, but never permit a campaign send policy
    # to downgrade this safety invariant.
    merged["require_verified_email"] = True
    _validate_sequence_binding(tenant_id, merged.get("sequence_id"))
    if status == "active":
        _audience(tenant_id, merged.get("icp_id"))
    return merged


def _audience(tenant_id: str, icp_id: Optional[str]) -> dict:
    """Who the campaign writes to. Without it the search used to look for businesses like the sender, not like their buyers."""
    from app.integrations.prod.offers import needs_of
    rows = _sb().table("icp_profiles").select("*").eq("id", str(icp_id)).eq("tenant_id", tenant_id).limit(1).execute().data if icp_id else []
    if not rows or not str(rows[0].get("vertical") or "").strip():
        raise CampaignValidationError("audience_required")
    if not needs_of(rows[0].get("offer_category")) or rows[0].get("require_need") is False:
        raise CampaignValidationError("audience_needs_what_you_sell")  # we only write to a business with a proven need
    return rows[0]


def _sb(): return get_supabase()
def _now(): return datetime.now(timezone.utc)


def _next_day_start() -> str:
    return (_now() + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0).isoformat()


def list_campaigns(status: Optional[str] = None, *, tenant_id: Optional[str] = None) -> list[dict]:
    q = _sb().table("autonomous_campaigns").select("*").order("created_at", desc=True).limit(200)
    if tenant_id:
        q = q.eq("tenant_id", tenant_id)
    if status: q = q.eq("status", status)
    return q.execute().data or []


def get_campaign(cid: str, *, tenant_id: Optional[str] = None) -> Optional[dict]:
    q = _sb().table("autonomous_campaigns").select("*").eq("id", cid).limit(1)
    if tenant_id:
        q = q.eq("tenant_id", tenant_id)
    rows = q.execute().data or []
    return rows[0] if rows else None


def create_campaign(**fields: Any) -> dict:
    row = {k: v for k, v in fields.items() if v is not None}
    row.setdefault("status", "draft")
    row.setdefault("created_by", "admin")
    row.setdefault("next_discovery_at", _now().isoformat())
    row = _validate_campaign_fields(row)
    created = _sb().table("autonomous_campaigns").insert(row).execute().data or []
    return created[0] if created else {}


def update_campaign(cid: str, *, tenant_id: Optional[str] = None, **fields: Any) -> dict:
    existing = get_campaign(cid, tenant_id=tenant_id)
    if not existing:
        return {}
    patch = {k: v for k, v in fields.items() if v is not None}
    merged = _validate_campaign_fields(patch, existing=existing)
    patch["require_verified_email"] = True
    patch["updated_at"] = _now().isoformat()
    if patch.get("status") == "active" and "next_discovery_at" not in patch:
        patch["next_discovery_at"] = _now().isoformat()
    q = _sb().table("autonomous_campaigns").update(patch).eq("id", cid)
    if tenant_id:
        q = q.eq("tenant_id", tenant_id)
    rows = q.execute().data or []
    return rows[0] if rows else {}


def daily_stats(cid: str) -> dict:
    day = _now().date().isoformat()
    rows = _sb().table("autonomous_campaign_daily").select("*").eq("campaign_id", cid).eq("day", day).limit(1).execute().data or []
    return rows[0] if rows else {"campaign_id": cid, "day": day, "leads_discovered": 0, "emails_sent": 0, "emails_reserved": 0}


@to_async
def tick(limit: int = 10) -> dict:
    now = _now().isoformat()
    due = (_sb().table("autonomous_campaigns").select("*").eq("status", "active").lte("next_discovery_at", now).order("next_discovery_at").limit(limit).execute().data or [])
    from app.integrations.prod import jobs
    import app.integrations.prod.job_handlers  # noqa: F401
    queued = 0
    for c in due:
        # Advance before queueing to prevent duplicate discovery on concurrent ticks.
        next_at = (_now() + timedelta(hours=max(1, int(c.get("schedule_hours") or 24)))).isoformat()
        _sb().table("autonomous_campaigns").update({"next_discovery_at": next_at, "updated_at": now}).eq("id", c["id"]).eq("status", "active").execute()
        payload = {"campaign_id": c["id"]}
        handoff = jobs.submit(
            "autonomous.campaign_run", payload, tenant_id=c["tenant_id"],
            idempotency_key=f"campaign:{c['id']}:{c.get('next_discovery_at') or now}",
            operation_kind="autonomous.campaign_run", priority=-1,
            created_by="autonomous_campaign", provider_required=True,
        )
        jid = jobs.accepted_job_id(handoff)
        if jid: queued += 1
    return {"ok": True, "due": len(due), "queued": queued}


async def run(campaign_id: str, *, execution_context: dict | None = None) -> dict:
    c = (await offload(get_campaign, campaign_id))
    if not c or c.get("status") != "active":
        return {"ok": False, "error": "campaign_not_active"}
    try:
        _validate_campaign_fields(c)
        audience = await offload(_audience, str(c["tenant_id"]), c.get("icp_id"))
    except CampaignValidationError as exc:
        return {"ok": False, "error": exc.code}
    stats = (await offload(daily_stats, campaign_id))
    active_enrollments = 0
    try:
        active_enrollments = int(getattr((await aexec(_sb().table("email_sequence_enrollments").select("id", count="exact").eq("campaign_id", campaign_id).in_("status", ["active", "sending"]).limit(1))), "count", 0) or 0)
    except Exception:
        active_enrollments = 0
    capacity = max(0, int(c.get("max_active_enrollments") or 5000) - active_enrollments)
    remaining = min(capacity, max(0, int(c.get("daily_new_lead_limit") or 25) - int(stats.get("leads_discovered") or 0)))
    if remaining <= 0:
        # Target met: sleep until tomorrow's fresh target instead of ticking every schedule_hours.
        (await aexec(_sb().table("autonomous_campaigns").update({"next_discovery_at": _next_day_start()}).eq("id", campaign_id)))
        return {"ok": True, "skipped": "daily_new_lead_limit_reached"}
    try:
        from app.integrations.prod.pipeline import run_pipeline
        result = await run_pipeline(
            tenant_id=c["tenant_id"], icp_id=c.get("icp_id"),
            industry=audience["vertical"].strip(),
            locations=c.get("locations") or audience.get("geo") or None, queries=c.get("queries") or audience.get("keywords") or None,
            allow_tier_b=True, deliver=False, exhaustive_discovery=False,
            campaign_mode="quality_campaign",
            target_new_leads=remaining, max_assignments=remaining, min_score=int(c.get("score_threshold") or 0),
            require_verified_email=True,
            execution_context=execution_context,
        )
        assigned = list(result.get("assignment_ids") or [])
        day = _now().date().isoformat()
        added = int(result.get("assigned") or len(assigned))
        current = ((await aexec(_sb().table("autonomous_campaign_daily").select("leads_discovered").eq("campaign_id", campaign_id).eq("day", day).limit(1))).data or [])
        current_n = int(current[0].get("leads_discovered") or 0) if current else 0
        (await aexec(_sb().table("autonomous_campaign_daily").upsert({
            "campaign_id": campaign_id, "day": day,
            "leads_discovered": current_n + added,
        }, on_conflict="campaign_id,day")))
        if assigned:
            try:
                (await aexec(_sb().table("lead_assignments").update({"source_campaign_id": campaign_id, "lifecycle_stage": "contactable"}).in_("id", assigned)))
            except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
        enrolled = 0
        if c.get("sequence_id") and assigned:
            from app.integrations.prod.sequences import enroll_leads
            enr = await enroll_leads(c["tenant_id"], c["sequence_id"], assigned, campaign_id=campaign_id, ai_copy_enabled=bool(c.get("generate_ai_copy", True)))
            enrolled = int(enr.get("enrolled") or 0)
        try:
            from app.integrations.prod.agent_run_evidence import record_outcomes
            # Only what ran here: send-time gates and copy generation happen later, so copy is noted as deferred.
            items = [("outreach", "sequence_enrollment", {"enrolled": enrolled, "sequence_id": c.get("sequence_id"), "campaign_id": campaign_id})] if enrolled > 0 else []
            if enrolled > 0 and c.get("generate_ai_copy", True):
                items.insert(0, ("personalization", "ai_copy_enabled", {"enrolled": enrolled, "summary": "copy is generated at send time"}))
            if items:
                await record_outcomes(c["tenant_id"], result.get("run_id"), items, "autonomous-campaign")
        except Exception as exc:
            logger.debug("campaign agent evidence skipped: %s", type(exc).__name__)
        # Under target and this run made progress: re-tick soon. Target met: wait for tomorrow.
        # No progress keeps the schedule_hours back-off set by tick() so an exhausted ICP is not hammered.
        patch = {"last_discovery_at": _now().isoformat(), "last_discovery_result": {**result, "auto_enrolled": enrolled}}
        if current_n + added >= int(c.get("daily_new_lead_limit") or 25):
            patch["next_discovery_at"] = _next_day_start()
        elif added > 0:
            patch["next_discovery_at"] = (_now() + timedelta(minutes=int(os.getenv("CAMPAIGN_RETICK_MINUTES", "15")))).isoformat()
        (await aexec(_sb().table("autonomous_campaigns").update(patch).eq("id", campaign_id)))
        return {**result, "auto_enrolled": enrolled, "campaign_id": campaign_id}
    except Exception as exc:
        logger.exception("autonomous campaign failed %s", campaign_id)
        (await aexec(_sb().table("autonomous_campaigns").update({"status": "error", "last_discovery_result": {"error": str(exc)[:1000]}, "updated_at": _now().isoformat()}).eq("id", campaign_id)))
        raise
