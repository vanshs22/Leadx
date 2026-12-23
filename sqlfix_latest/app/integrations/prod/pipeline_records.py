"""What a run writes about itself: board, counts, progress and how it ended.

Moved out of ``pipeline``. Calls go through ``_pipeline()`` where callers and tests replace a function there.
"""
from __future__ import annotations

from app.services.aio import aexec, to_async
import logging
import os
from datetime import datetime, timezone
from typing import Any, Optional
from app.layers.persistence_layer import record_stage_transition
from app.core.runtime_config import MAX_LEADS_PER_RUN
from app.integrations.prod.pipeline_admission import (  # noqa: F401 - callers and tests import these from here
    _TERMINAL_RUN_STATUSES,
    _ACTIVE_RUN_STATUSES,
    _FENCE_CACHE,
    FreshRunAdmissionError,
    classify_run_state,
    _execution_allows_write,
    validate_fresh_run_admission,
)

logger = logging.getLogger("lead_engine.pipeline")


def _pipeline():
    from app.integrations.prod import pipeline
    return pipeline


def _reconcile_run_board(
    run_id: str, tenant_id: Optional[str], leads: list[dict],
    gated_ids: set[str], assigned_ids: set[str],
    execution_context: Optional[dict] = None,
) -> int:
    """Final correctness barrier for the operator run board."""
    if not run_id or not leads or not _pipeline()._execution_allows_write(execution_context):
        return 0
    sb = _pipeline().get_supabase()
    rows, seen = [], set()
    now = datetime.now(timezone.utc).isoformat()
    for idx, lead in enumerate(leads):
        lid = str(lead.get("id") or "")
        if not lid or lid in seen:
            continue
        seen.add(lid)
        rejected = str(lead.get("_stage_status") or "") == "rejected"
        stage = "gated" if rejected else ("assigned" if lid in assigned_ids else ("gated" if lid in gated_ids else ("enriched" if lead.get("enrichment_ok") else "discovered")))
        stage_status = "rejected" if rejected else "accepted"
        stage_reason = lead.get("_stage_reason")
        sources = lead.get("sources")
        source = lead.get("source") or (sources[0] if isinstance(sources, list) and sources else None)
        rows.append({"run_id":run_id,"lead_id":lid,"tenant_id":tenant_id,"stage":stage,"tier":lead.get("tier"),"included":True,"score":int(lead.get("score") or 0) if lead.get("score") is not None else None,"source":source,"name":lead.get("name") or lead.get("company_name"),"phone":lead.get("phone_e164") or lead.get("phone") or lead.get("phone_normalized"),"website":lead.get("website"),"city":lead.get("city"),"position":idx,"stage_status":stage_status,"stage_reason":stage_reason,"updated_at":now})
    if not rows:
        return 0
    try:
        sb.table("pipeline_run_leads").upsert(rows, on_conflict="run_id,lead_id").execute()
        return len(rows)
    except Exception:
        ok=0
        for i in range(0,len(rows),25):
            try:
                sb.table("pipeline_run_leads").upsert(rows[i:i+25], on_conflict="run_id,lead_id").execute()
                ok += len(rows[i:i+25])
            except Exception:
                logger.warning("run board chunk failed", exc_info=True)
        return ok


@to_async
def _board_upsert(
    run_id: str,
    lead_id: str,
    tenant_id: Optional[str],
    stage: str,
    lead: dict,
    position: int = 0,
    execution_context: Optional[dict] = None,
    stage_status: str = "accepted",
    stage_reason: Optional[str] = None,
    assignment_id: Optional[str] = None,
    assume_new: bool = False,
) -> None:
    """Write a compatibility card only after its durable stage barrier."""
    if not run_id or not lead_id or not _pipeline()._execution_allows_write(execution_context):
        return
    sb = _pipeline().get_supabase()
    # Keep the existing board vocabulary while recording the stricter durable
    # lifecycle. Discovery is the verification admission point; later stages
    # cannot move backwards or overwrite a terminal outcome.
    durable_stage = {
        "discovered": "verification", "enriched": "scoring", "gated": "gating",
        "assigned": "assignment", "crm": "crm", "delivery": "delivery",
    }.get(str(stage).lower(), str(stage).lower())
    row = {
        "tier": (lead.get("tier") or None),
        "score": int(lead.get("score") or 0) if lead.get("score") is not None else None,
        "source": lead.get("source") or (lead.get("sources") or [None])[0] if isinstance(lead.get("sources"), list) else lead.get("source"),
        "name": lead.get("name") or lead.get("company_name"),
        "phone": lead.get("phone_e164") or lead.get("phone") or lead.get("phone_normalized"),
        "website": lead.get("website"),
        "city": lead.get("city"),
        "position": position,
        "stage": stage,
    }
    if isinstance(row.get("source"), list):
        row["source"] = row["source"][0] if row["source"] else None
    # One write: the transition and the board card's display columns go in the same upsert.
    transition = record_stage_transition.__sync__(
        str(tenant_id or ""), str(run_id), str(lead_id), durable_stage,
        stage_status, reason=stage_reason, assignment_id=assignment_id,
        metadata={"board_stage": stage}, supabase=sb, extra=row, assume_new=assume_new, fast=os.getenv("LEADX_STAGE_FAST", "1") == "1",
    )
    if not transition.get("ok"):
        logger.warning("run board stage rejected run=%s lead=%s reason=%s", run_id, lead_id, transition.get("reason"))


async def _authoritative_target_counts(
    run_id: str,
    tenant_id: str,
    assignment_ids: list[str] | None,
    *,
    target: int,
    metric: str,
) -> dict[str, Any]:
    """Read the durable run board and assignment rows before terminal status."""
    from app.integrations.prod.discovery_runtime import reconcile_business_state

    try:
        sb = _pipeline().get_supabase()
        # A run keeps one board card per candidate, which can exceed MAX_LEADS_PER_RUN (candidates are over-admitted). A single
        # capped read dropped the newest cards, i.e. the assignments, and made finished runs look short. Page through all of them.
        board_rows: list[dict] = []
        for offset in range(0, MAX_LEADS_PER_RUN * 20, 1000):
            page = (await aexec(
                sb.table("pipeline_run_leads").select("*")
                .eq("run_id", str(run_id)).eq("tenant_id", str(tenant_id))
                .order("updated_at", desc=False).order("lead_id", desc=False).range(offset, offset + 999)
            )).data or []
            board_rows += page
            if len(page) < 1000:
                break
        board_assignment_ids = {
            str(row.get("crm_assignment_id"))
            for row in board_rows
            if row.get("crm_assignment_id")
        }
        requested_assignment_ids = {str(value) for value in (assignment_ids or []) if value}
        # The run board is the only durable link between a run and the
        # tenant-scoped assignment table. Never let a caller-supplied ID from
        # another run become part of this run's completion counts.
        ids = sorted(board_assignment_ids)
        if requested_assignment_ids and board_assignment_ids:
            ids = sorted(requested_assignment_ids & board_assignment_ids)
        assignment_scope_missing = bool(requested_assignment_ids and not board_assignment_ids)
        assignment_rows = []
        if ids:
            assignment_rows = (await aexec(
                sb.table("lead_assignments").select("*")
                .eq("tenant_id", str(tenant_id)).in_("id", list(dict.fromkeys(ids)))
                .limit(MAX_LEADS_PER_RUN)
            )).data or []

        # CRM and client-facing projections are separate durable read models.
        # Completion requires both to contain exactly the active assignments;
        # assignment.crm_status alone is not proof that either view is visible.
        company_ids = {str(row.get("crm_company_id")) for row in assignment_rows if row.get("crm_company_id")}
        contact_ids = {str(row.get("crm_contact_id")) for row in assignment_rows if row.get("crm_contact_id")}
        companies = []
        contacts = []
        if company_ids:
            companies = (await aexec(
                sb.table("companies").select("id,tenant_id")
                .eq("tenant_id", str(tenant_id)).in_("id", list(company_ids)).limit(MAX_LEADS_PER_RUN)
            )).data or []
        if contact_ids:
            contacts = (await aexec(
                sb.table("contacts").select("id,tenant_id")
                .eq("tenant_id", str(tenant_id)).in_("id", list(contact_ids)).limit(MAX_LEADS_PER_RUN)
            )).data or []
        company_set = {str(row.get("id")) for row in companies}
        contact_set = {str(row.get("id")) for row in contacts}
        crm_projections = [
            {
                "assignment_id": row.get("id"),
                "crm_saved": bool(
                    row.get("crm_status") == "saved"
                    and str(row.get("crm_company_id") or "") in company_set
                    and str(row.get("crm_contact_id") or "") in contact_set
                ),
            }
            for row in assignment_rows
        ]
        client_rows = []
        if ids:
            client_rows = (await aexec(
                sb.table("crm_lead_cards").select("assignment_id,tenant_id")
                .eq("tenant_id", str(tenant_id)).in_("assignment_id", ids).limit(MAX_LEADS_PER_RUN)
            )).data or []
        counts = reconcile_business_state(
            board_rows, assignment_rows, target=target, metric=metric,
            crm_projections=crm_projections, client_rows=client_rows,
        )
        # A target run with no board or client projection cannot truthfully
        # claim that stage counts reconciled, even if assignment rows exist.
        if not board_rows:
            counts["reconciled"] = False
            counts["mismatch_reason"] = "run_board_unavailable"
        elif assignment_scope_missing:
            counts["reconciled"] = False
            counts["mismatch_reason"] = "assignment_run_projection_unavailable"
        elif ids and not assignment_rows:
            counts["reconciled"] = False
            counts["mismatch_reason"] = "assignment_projection_unavailable"
        elif ids and not client_rows:
            counts["reconciled"] = False
            counts["mismatch_reason"] = "client_projection_unavailable"
        return counts
    except Exception as exc:
        logger.error("authoritative target reconciliation failed run=%s: %s", run_id, type(exc).__name__)
        return {
            "discovered": 0, "enriched": 0, "qualified": 0, "assigned": 0,
            "reserved": 0, "delivered": 0, "crm_saved": 0, "client_visible": 0,
            "failed": 0, "delivery_failed": 0, "replaced": 0,
            "remaining": max(0, int(target or 0)), "shortfall": max(0, int(target or 0)),
            "target": max(0, int(target or 0)),
            "target_metric": "delivered" if str(metric).lower() == "delivered" else "assigned",
            "satisfied": 0, "reconciled": False,
            "mismatch_reason": "authoritative_counts_unavailable",
        }


async def _persist_discovery_provider_results(request_id: str | None, tenant_id: str, leads: list[dict]) -> bool:
    """Persist raw provider/local results before any progress counter advances."""
    if not request_id or not leads:
        return True
    sb = _pipeline().get_supabase()
    rows = []
    for lead in leads:
        lead_id = str(lead.get("id") or "")
        if not lead_id:
            continue
        provenance = lead.get("source_provenance") if isinstance(lead.get("source_provenance"), dict) else {}
        rows.append({
            "request_id": request_id, "tenant_id": tenant_id, "lead_id": lead_id,
            "status": "completed", "persisted": True,
            "qualifying": bool(lead.get("qualifying", lead.get("quality_gate", {}).get("eligible"))),
            "billable": bool(lead.get("billable", provenance.get("billable", True))),
            "source": lead.get("source") or provenance.get("source") or "unknown",
            "provenance": provenance, "result": {k: v for k, v in lead.items() if not str(k).startswith("_")},
        })
    if not rows:
        return True
    try:
        await aexec(sb.table("discovery_provider_results").upsert(rows, on_conflict="request_id,lead_id"))
        from app.integrations.prod.discovery_runtime import project_progress
        request_rows = (await aexec(sb.table("discovery_requests").select("requested_leads").eq("id", request_id).eq("tenant_id", tenant_id).limit(1))).data or []
        requested = int(request_rows[0].get("requested_leads") or len(rows)) if request_rows else len(rows)
        persisted_rows = (await aexec(sb.table("discovery_provider_results").select("*").eq("request_id", request_id).eq("tenant_id", tenant_id))).data or rows
        projection = project_progress([], persisted_rows, requested)
        await aexec(sb.table("discovery_requests").update({
            "progress_total": projection["total"], "progress_completed": projection["completed"],
            "progress_failed": projection["failed"], "progress_skipped": projection["skipped"],
            "progress_remaining": projection["remaining"], "progress_qualifying": projection["qualifying"],
            "progress_billable": projection["billable"], "progress_shortfall": projection["shortfall"],
            "meta": {"progress": projection},
        }).eq("id", request_id).eq("tenant_id", tenant_id))
        return True
    except Exception as exc:
        logger.error("discovery provider result persistence failed request_id=%s: %s", request_id, type(exc).__name__)
        return False


@to_async
def _progress_run(run_id: str, status: str = "running", **counts) -> None:
    """Live counters for admin UI polling (discovered / enriched / gated / assigned / delivered)."""
    execution_context = counts.pop("execution_context", None)
    if not run_id or not _pipeline()._execution_allows_write(execution_context):
        return
    sb = _pipeline().get_supabase()
    payload = {"status": status}
    for k in ("discovered", "enriched", "gated_ok", "assigned", "delivered", "stored"):
        if k in counts and counts[k] is not None:
            payload[k] = int(counts[k])
    if "meta" in counts and isinstance(counts["meta"], dict):
        payload["meta"] = {**counts["meta"], "last_progress_at": datetime.now(timezone.utc).isoformat()}
    msg = (
        f"PROGRESS {run_id[:8]} status={status} "
        f"discovered={payload.get('discovered')} enriched={payload.get('enriched')} "
        f"gated={payload.get('gated_ok')} assigned={payload.get('assigned')} "
        f"delivered={payload.get('delivered')} meta={(payload.get('meta') or {}).get('message')}"
    )
    logger.info(msg)
    print(msg, flush=True)
    try:
        sb.table("pipeline_runs").update(payload).eq("id", run_id).eq("status", "running").execute()
        # Update heartbeat via jobs table for reliable polling
        context = (execution_context or {})
        job_id = str(context.get("job_id") or "")
        if job_id:
            try:
                sb.table("jobs").update({"updated_at": datetime.now(timezone.utc).isoformat()}).eq("id", job_id).execute()
            except Exception:
                __import__("logging").getLogger(__name__).debug("non-fatal error ignored", exc_info=True)
    except Exception as e:
        logger.warning("progress update failed: %s", e)


def _sanitize_stop_reason(status: str, summary: dict, error: str = "") -> str:
    """Keep one bounded, non-secret lifecycle reason on every terminal write."""
    raw = summary.get("stop_reason")
    if raw is None or not str(raw).strip():
        if status == "completed":
            raw = "target_met"
        elif status == "cancelled":
            raw = "cancelled"
        elif status == "partial" and not error and summary.get("target_count") is not None:
            raw = "timed_out"
        elif status == "failed" and not error and summary.get("target_count") is not None:
            raw = "lease_lost"
        else:
            raw = status or "unknown"
    value = "".join(char if char.isalnum() or char in "._-" else "_" for char in str(raw).lower())
    return value[:80] or "unknown"


@to_async
def _finish_run(run_id: str, status: str, summary: dict, error: str = "", execution_context: Optional[dict] = None) -> None:
    """Close only an active run owned by this execution identity."""
    if not run_id or not _pipeline()._execution_allows_write(execution_context):
        return
    sb = _pipeline().get_supabase()
    reconciliation = summary.get("reconciliation") if isinstance(summary.get("reconciliation"), dict) else None
    if status == "completed" and int(summary.get("target_count", summary.get("target_assignments", 0)) or 0) > 0:
        authoritative = summary.get("authoritative_counts")
        scope = summary.get("authoritative_scope")
        metric = "delivered" if str(summary.get("target_metric") or "assigned").lower() == "delivered" else "assigned"
        target = int(summary.get("target_count", summary.get("target_assignments", 0)) or 0)
        assigned = int(authoritative.get("assigned") or 0) if isinstance(authoritative, dict) else 0
        reserved = int(authoritative.get("reserved") or 0) if isinstance(authoritative, dict) else 0
        delivered = int(authoritative.get("delivered") or 0) if isinstance(authoritative, dict) else 0
        crm_saved = int(authoritative.get("crm_saved") or 0) if isinstance(authoritative, dict) else 0
        client_visible = int(authoritative.get("client_visible") or 0) if isinstance(authoritative, dict) else 0
        scope_ok = isinstance(scope, dict) and str(scope.get("run_id") or "") == str(run_id)
        tenant_id = (execution_context or {}).get("tenant_id") or summary.get("tenant_id")
        scope_ok = scope_ok and str(scope.get("tenant_id") or "") == str(tenant_id or "")
        satisfied = delivered if metric == "delivered" else assigned
        if (
            not isinstance(authoritative, dict)
            or not scope_ok
            or not reconciliation
            or reconciliation.get("status") != "reconciled"
            or reconciliation.get("mismatch_reason")
            or authoritative.get("reconciled") is not True
            or assigned < delivered
            or reserved > assigned
            or crm_saved != assigned
            or client_visible != assigned
            or satisfied < target
        ):
            status = "partial" if assigned or delivered else "failed"
            if not summary.get("stop_reason"):
                summary["stop_reason"] = "delivery_shortfall" if metric == "delivered" and satisfied < target else "target_met"
            blocker = (summary.get("dependency_name") or "dependency") + "_unavailable" if summary.get("dependency_outcome") == "unavailable" else None
            error = error or blocker or str((reconciliation or {}).get("mismatch_reason") or "count_reconciliation_blocked")
    elif status == "completed" and (
        not reconciliation
        or reconciliation.get("status") != "reconciled"
        or reconciliation.get("mismatch_reason")
    ):
        # A caller-supplied completed status is only a proposal.  Missing or
        # contradictory durable reconciliation must remain visible as a
        # retryable shortfall rather than a successful run.
        status = "partial" if int(summary.get("assigned_to_tenant", summary.get("assigned", 0)) or 0) else "failed"
        error = error or str((reconciliation or {}).get("mismatch_reason") or "count_reconciliation_blocked")
    stop_reason = _sanitize_stop_reason(status, summary, error)
    # Promote the already-sanitized target measurement into the terminal run
    # envelope without creating a second evidence schema. Defaults stay
    # explicitly unobserved so a missing dependency cannot look like a pass.
    measurement = summary.get("target_speed_measurement") or summary.get("target5_measurement")
    if isinstance(measurement, dict):
        for field in (
            "environment_class", "evidence_class", "target_metric", "elapsed_seconds",
            "stage_timings", "queue_outcome", "provider_outcome", "cancellation_outcome",
            "timeout_outcome", "dependency_mode", "authenticated_scope", "terminal_status",
            "failures", "authoritative_counts", "forbidden_action_counters",
        ):
            if summary.get(field) is None and measurement.get(field) is not None:
                summary[field] = measurement[field]
    context_evidence = str((execution_context or {}).get("evidence_class") or "static")
    if context_evidence not in {"static", "local", "synthetic/offline", "UAT", "live/provider"}:
        context_evidence = "static"
    context_environment = str((execution_context or {}).get("environment_class") or "unknown")
    terminal_evidence_defaults = {
        "environment_class": context_environment[:64],
        "evidence_class": context_evidence,
        "target_metric": summary.get("target_metric") or "assigned",
        "elapsed_seconds": summary.get("elapsed_seconds", 0),
        "stage_timings": {},
        "queue_outcome": {"status": "not_recorded"},
        "provider_outcome": {"status": "not_recorded"},
        "cancellation_outcome": {"status": "not_requested", "fenced": 0, "late_writes": 0},
        "timeout_outcome": {"status": "not_recorded"},
        "dependency_mode": "unverified",
        "authenticated_scope": "tenant_scoped" if (execution_context or {}).get("tenant_id") else "not_recorded",
        "terminal_status": status,
        "failures": {},
        "authoritative_counts": summary.get("authoritative_counts") or {},
        "forbidden_action_counters": {"email": 0, "outreach": 0, "campaign": 0, "stripe": 0, "ses": 0},
    }
    for field, default in terminal_evidence_defaults.items():
        if summary.get(field) is None:
            summary[field] = default
    summary["terminal_status"] = status
    summary["stop_reason"] = stop_reason
    meta = {k: summary.get(k) for k in (
        "industry", "locations", "campaign_mode", "top_leads", "stage", "message",
        "board_lead_ids", "target_assignments", "requested_target", "effective_target",
        "quota_limited", "assignment_blockers", "shortfall", "stop_reason", "rounds_used",
        "target_mode", "quota_remaining_after", "lane_telemetry", "coverage", "freshness",
        "reuse_counts", "agent_execution", "agent_evidence_rows", "post_delivery_agents", "verified_count",
        "scored_count", "remaining_gap", "remaining", "reserved", "failed", "qualified",
        "client_visible", "assignment_confirmed", "persisted_qualifying", "persisted_contactable",
        "tranche", "reconciliation", "stop_projection", "authoritative_counts", "authoritative_scope",
        "environment_class", "evidence_class", "target_metric", "elapsed_seconds", "stage_timings",
        "queue_outcome", "provider_outcome", "cancellation_outcome", "timeout_outcome",
        "dependency_mode", "authenticated_scope", "terminal_status", "failures",
        "forbidden_action_counters", "target_speed_measurement", "target5_measurement",
        "target5_timing_evaluation", "crm_saved",
    ) if summary.get(k) is not None}
    meta["stop_reason"] = stop_reason
    meta["last_progress_at"] = datetime.now(timezone.utc).isoformat()
    payload = {
        "status": status,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "discovered": int(summary.get("discovered", 0) or 0),
        "stored": int(summary.get("stored_global", summary.get("stored", 0)) or 0),
        "enriched": int(summary.get("enriched", 0) or 0),
        "gated_ok": int(summary.get("passed_quality_gate", summary.get("gated_ok", 0)) or 0),
        "assigned": int(summary.get("assigned_to_tenant", summary.get("assigned", 0)) or 0),
        "delivered": int(summary.get("delivered", 0) or 0),
        "target_metric": summary.get("target_metric") or "assigned",
        "target_count": int(summary.get("target_count", summary.get("target_assignments", 0)) or 0),
        "reconciliation_status": (summary.get("reconciliation") or {}).get("status") if isinstance(summary.get("reconciliation"), dict) else None,
        "reconciliation_reason": (summary.get("reconciliation") or {}).get("mismatch_reason") if isinstance(summary.get("reconciliation"), dict) else None,
        "error_message": (error or None),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "meta": meta,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    tenant_id = (execution_context or {}).get("tenant_id") or summary.get("tenant_id")
    def _finish_update(data: dict):
        query = sb.table("pipeline_runs").update(data).eq("id", run_id).in_("status", ["queued", "running"])
        if tenant_id:
            query = query.eq("tenant_id", str(tenant_id))
        return query.execute()

    try:
        _finish_update(payload)
        logger.info("FINISH run_id=%s status=%s gated=%s assigned=%s", run_id[:8], status, payload["gated_ok"], payload["assigned"])
        print(f"FINISH run_id={run_id} status={status}", flush=True)
    except Exception as e:
        logger.exception("CRITICAL finish_run failed for %s: %s", run_id, e)
        try:
            # Older schemas do not have the additive target/reconciliation
            # columns. Preserve the terminal transition and legacy counters.
            compatible_payload = dict(payload)
            for optional in ("target_metric", "target_count", "reconciliation_status", "reconciliation_reason"):
                compatible_payload.pop(optional, None)
            _finish_update(compatible_payload)
            return
        except Exception:
            __import__("logging").getLogger(__name__).debug("non-fatal error ignored", exc_info=True)
        try:
            fallback = {
                "status": status if status in ("completed", "partial", "failed", "cancelled") else "failed",
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "error_message": (error or str(e))[:500],
            }
            _finish_update(fallback)
        except Exception as e2:
            logger.exception("finish_run fallback also failed: %s", e2)
            raise RuntimeError(f"Could not finalize pipeline run {run_id}: {e2}") from e2
