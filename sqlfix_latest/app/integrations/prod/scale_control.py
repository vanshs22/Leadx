"""Production-scale control plane: worker leases, queue health and atomic idempotency."""
from __future__ import annotations
from datetime import datetime, timezone, timedelta
import logging
import os
import time
from app.memory import supabase_client
from app.layers.telemetry import emit as emit_telemetry, error_code as telemetry_error_code

logger = logging.getLogger("lead_engine.scale_control")


def _sb(): return supabase_client.get_supabase()  # looked up per call so tests and failover can swap the client
def _now(): return datetime.now(timezone.utc).isoformat()


def _read_with_retry(factory, *, attempts: int = 3):
    """Retry transient read-only health probes before declaring degradation."""
    last = None
    for attempt in range(max(1, attempts)):
        try:
            return factory().execute().data or []
        except Exception as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(0.2 * (attempt + 1))
    raise last


class WorkerHealthError(RuntimeError):
    """Worker health evidence could not be durably persisted."""


def worker_heartbeat(
    worker_id: str,
    *,
    kinds: list[str] | None = None,
    capacity: int = 1,
    status: str = "unready",
    active_jobs: int = 0,
    queue_capable: bool = False,
    queue_checked_at: str | None = None,
    reclaim_capable: bool | None = None,
    reclaim_checked_at: str | None = None,
    last_terminal_error_category: str | None = None,
) -> dict:
    """Persist sanitized worker state.

    ``ready`` is emitted only by a worker that has completed a queue
    capability probe.  ``observed_at`` is the timestamp of that evidence and
    uses an existing schema column, so this change remains compatible with
    deployed heartbeat tables.
    """
    now = _now()
    normalized_status = str(status or "unready").lower()
    if reclaim_capable is None:
        reclaim_capable = bool(queue_capable)
    if normalized_status in {"healthy", "ready"} and (not queue_capable or not reclaim_capable):
        normalized_status = "unready"
    row = {
        "worker_id": str(worker_id)[:128],
        "kinds": [str(kind)[:128] for kind in (kinds or [])[:100]],
        "capacity": max(1, int(capacity)),
        "status": normalized_status,
        "active_jobs": max(0, int(active_jobs)),
        "last_seen_at": now,
        "observed_at": queue_checked_at or now,
        "updated_at": now,
        "queue_capability": bool(queue_capable),
        "queue_checked_at": queue_checked_at or now,
        "reclaim_capability": bool(reclaim_capable),
        "reclaim_checked_at": reclaim_checked_at or queue_checked_at or now,
        "last_terminal_error_category": str(last_terminal_error_category)[:80] if last_terminal_error_category else None,
    }
    try:
        try:
            persisted = _sb().table("worker_heartbeats").upsert(row, on_conflict="worker_id").execute().data or [row]
        except Exception as exc:
            # Existing installations may not have the additive columns yet;
            # preserve the old heartbeat contract while migration rolls out.
            message = str(exc).lower()
            if not any(token in message for token in ("column", "schema", "pgrst")):
                raise
            legacy = {key: value for key, value in row.items() if key not in {
                "queue_capability", "queue_checked_at", "reclaim_capability",
                "reclaim_checked_at", "last_terminal_error_category",
            }}
            persisted = _sb().table("worker_heartbeats").upsert(legacy, on_conflict="worker_id").execute().data or [legacy]
        result = dict(persisted[0]) if persisted else dict(row)
        # This field is intentionally returned for local health serialization;
        # it is not sent to the legacy table whose schema has no such column.
        result["queue_capability"] = bool(queue_capable)
        result["queue_checked_at"] = queue_checked_at or now
        result["reclaim_capability"] = bool(reclaim_capable)
        result["reclaim_checked_at"] = reclaim_checked_at or queue_checked_at or now
        result["last_terminal_error_category"] = row["last_terminal_error_category"]
        return result
    except Exception as exc:
        emit_telemetry(
            logger, logging.ERROR, "worker.heartbeat_persist_failed",
            worker_id=row["worker_id"], status="unready", dependency="health_store",
            outcome="persist_failed", error_code=telemetry_error_code(exc),
        )
        raise WorkerHealthError("worker health evidence unavailable") from exc


def _safe_worker(row: object) -> dict:
    if not isinstance(row, dict):
        return {}
    status = str(row.get("status") or "unknown")[:32]
    last_seen = str(row.get("last_seen_at"))[:64] if row.get("last_seen_at") else None
    queue_checked = str(row.get("queue_checked_at") or last_seen)[:64] if (row.get("queue_checked_at") or last_seen) else None
    reclaim_checked = str(row.get("reclaim_checked_at") or queue_checked or last_seen)[:64] if (row.get("reclaim_checked_at") or queue_checked or last_seen) else None
    return {
        "worker_id": str(row.get("worker_id"))[:128] if row.get("worker_id") is not None else None,
        "kinds": [str(kind)[:128] for kind in (row.get("kinds") or [])[:100]],
        "capacity": max(0, int(row.get("capacity") or 0)),
        "active_jobs": max(0, int(row.get("active_jobs") or 0)),
        "status": status,
        "queue_capability": bool(row.get("queue_capability", status in {"ready", "healthy"})),
        "queue_checked_at": queue_checked,
        "reclaim_capability": bool(row.get("reclaim_capability", status in {"ready", "healthy"})),
        "reclaim_checked_at": reclaim_checked,
        "last_terminal_error_category": str(row.get("last_terminal_error_category"))[:80] if row.get("last_terminal_error_category") else None,
        "last_seen_at": last_seen,
        "observed_at": str(row.get("observed_at") or last_seen)[:64] if (row.get("observed_at") or last_seen) else None,
    }


def scale_health() -> dict:
    sb = _sb()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=120)).isoformat()
    worker_error = False
    queue_error = False
    try:
        workers = _read_with_retry(lambda: sb.table("worker_heartbeats").select("*").gte("last_seen_at", cutoff))
    except Exception as exc:
        emit_telemetry(
            logger, logging.WARNING, "worker.health_read_failed",
            status="degraded", dependency="health_store", outcome="read_failed",
            error_code=telemetry_error_code(exc),
        )
        workers = []
        worker_error = True
    try:
        jobs = _read_with_retry(lambda: (sb.table("jobs").select("status,created_at,started_at").in_("status", ["queued", "running", "failed"]).limit(5000) if hasattr(sb.table("jobs").select("status,created_at,started_at").in_("status", ["queued", "running", "failed"]), "limit") else sb.table("jobs").select("status,created_at,started_at").in_("status", ["queued", "running", "failed"])))
    except Exception as exc:
        emit_telemetry(
            logger, logging.WARNING, "queue.health_read_failed",
            status="degraded", dependency="durable_queue", outcome="read_failed",
            error_code=telemetry_error_code(exc),
        )
        jobs = []
        queue_error = True
    safe_workers = [_safe_worker(row) for row in workers]
    safe_workers = [row for row in safe_workers if row]
    # Rows from before this hardening may have no status. They remain visible
    # for compatibility, while all newly-published worker rows are explicit
    # ready/unready and require queue evidence.
    healthy_workers = [
        row for raw, row in zip(workers, safe_workers)
        if (
            row.get("status") in {"healthy", "ready"}
            and row.get("queue_capability") is True
            and row.get("reclaim_capability") is True
        )
        or (isinstance(raw, dict) and "status" not in raw)
    ]
    counts = {k: sum(1 for job in jobs if job.get("status") == k) for k in ("queued", "running", "failed")}
    oldest = None
    for job in jobs:
        if job.get("status") == "queued" and job.get("created_at") and (oldest is None or job["created_at"] < oldest):
            oldest = job["created_at"]
    age = 0
    if oldest:
        try:
            age = max(0, int((now - datetime.fromisoformat(oldest.replace("Z", "+00:00"))).total_seconds()))
        except Exception as exc:
            emit_telemetry(
                logger, logging.DEBUG, "queue.age_parse_skipped",
                status="degraded", dependency="durable_queue", outcome="age_unknown",
                operation="queue_age", error_code=telemetry_error_code(exc),
            )
    queue_ok = not queue_error and bool(healthy_workers) and age < int(os.getenv("QUEUE_ALERT_SECONDS", "900"))
    emit_telemetry(
        logger, logging.INFO if queue_ok else logging.WARNING, "queue.health_snapshot",
        status="ready" if queue_ok else "degraded", dependency="durable_queue",
        outcome="healthy" if queue_ok else "unavailable",
        queue_age_seconds=age, queue_capable=queue_ok,
        count=counts["queued"] + counts["running"],
    )
    return {
        "ok": not worker_error and queue_ok,
        "reason": "ok" if not worker_error and queue_ok else ("queue_unavailable" if queue_error else "worker_unavailable"),
        "workers": safe_workers,
        "queue": {**counts, "oldest_queued_seconds": age, "capable": queue_ok},
        "worker_count": len(safe_workers),
    }

def claim_idempotency(key: str, operation: str, *, tenant_id: str | None = None,
                      scope_hash: str | None = None, request_hash: str | None = None,
                      response: dict | None = None) -> tuple[bool, dict | None]:
    """Claim one HTTP mutation without hiding identity or dependency conflicts."""
    sb = _sb()
    params = {
        "p_key": key,
        "p_operation": operation,
        "p_tenant_id": tenant_id,
        "p_scope_hash": scope_hash,
        "p_request_hash": request_hash,
    }
    try:
        raw = sb.rpc("claim_operation_idempotency", params).execute().data or []
        row = raw[0] if isinstance(raw, list) and raw else raw if isinstance(raw, dict) else {}
        return bool(row.get("acquired")), row.get("existing_response")
    except Exception as rpc_error:
        # Compatibility fallback for installations without the RPC. The
        # unique index remains the write authority; this path only classifies
        # the row after an insert conflict and never deletes or overwrites it.
        try:
            inserted = sb.table("operation_idempotency").insert({
                "idempotency_key": key,
                "operation": operation,
                "tenant_id": tenant_id,
                "scope_hash": scope_hash or "",
                "request_hash": request_hash or "",
                "status": "processing",
                "response": response or {},
            }).execute().data or []
            if inserted:
                return True, None
        except Exception as insert_error:
            code = str(getattr(insert_error, "code", "") or "").upper()
            message = str(insert_error).lower()
            is_conflict = code in {"23505", "409"} or "duplicate" in message or "unique" in message
            if not is_conflict:
                emit_telemetry(
                    logger, logging.ERROR, "idempotency.claim_failed",
                    status="rejected", dependency="database", outcome="queue_failure",
                    reason_code="queue_dependency_failure", operation="claim",
                    error_code=telemetry_error_code(insert_error),
                )
                return False, {"idempotency_error": True, "reason_code": "queue_dependency_failure"}
        try:
            existing = (sb.table("operation_idempotency")
                        .select("tenant_id,response,status,scope_hash,request_hash")
                        .eq("idempotency_key", key)
                        .eq("operation", operation)
                        .limit(1).execute().data or [])
        except Exception as lookup_error:
            emit_telemetry(
                logger, logging.ERROR, "idempotency.lookup_failed",
                status="rejected", dependency="database", outcome="queue_failure",
                reason_code="queue_dependency_failure", operation="claim",
                error_code=telemetry_error_code(lookup_error),
            )
            return False, {"idempotency_error": True, "reason_code": "queue_dependency_failure"}
        if not existing:
            emit_telemetry(
                logger, logging.ERROR, "idempotency.conflict_unresolved",
                status="rejected", dependency="database", outcome="conflict_unresolved",
                reason_code="conflict_unresolved", operation="claim",
                error_code=telemetry_error_code(rpc_error),
            )
            return False, {"idempotency_error": True, "reason_code": "conflict_unresolved"}
        row = existing[0]
        if (row.get("tenant_id") != tenant_id
                or (row.get("scope_hash") or "") != (scope_hash or "")
                or (row.get("request_hash") or "") != (request_hash or "")):
            return False, {"idempotency_mismatch": True, "reason_code": "idempotency_mismatch"}
        if row.get("status") == "completed":
            return False, row.get("response")
        return False, {"reason": "active_duplicate", "reason_code": "active_duplicate"}
    except Exception as exc:
        emit_telemetry(
            logger, logging.ERROR, "idempotency.claim_failed",
            status="rejected", dependency="database", outcome="queue_failure",
            reason_code="queue_dependency_failure", operation="claim",
            error_code=telemetry_error_code(exc),
        )
        return False, {"idempotency_error": True, "reason_code": "queue_dependency_failure"}

def finish_idempotency(key:str,operation:str,response:dict,status:str='completed',*,scope_hash:str|None=None,request_hash:str|None=None):
    try:return _sb().rpc('finish_operation_idempotency',{'p_key':key,'p_operation':operation,'p_response':response or {},'p_status':status,'p_scope_hash':scope_hash,'p_request_hash':request_hash}).execute()
    except Exception:return _sb().table('operation_idempotency').update({'response':response or {},'status':status}).eq('idempotency_key',key).eq('operation',operation).eq('scope_hash',scope_hash or '').eq('request_hash',request_hash or '').execute()


def release_idempotency(key: str, operation: str, *, scope_hash: str|None=None) -> None:
    """Release only this caller's claim; never delete another session's key."""
    _sb().rpc("release_operation_idempotency", {"p_key": key, "p_operation": operation, "p_scope_hash": scope_hash}).execute()


def adaptive_target_state(
    target: int,
    *,
    assignment_confirmed: int = 0,
    persisted_qualifying: int = 0,
    persisted_contactable: int = 0,
    budget_remaining: int | float | None = None,
    current_tranche: int | None = None,
    refill_used: bool = False,
    metric: str = "assigned",
    delivered: int = 0,
) -> dict:
    """Coordinate target stop and tranche admission without provider I/O."""
    from app.integrations.prod.lead_selection_planner import adaptive_tranche_decision
    from app.integrations.prod.discovery_runtime import target_stop_projection

    decision = adaptive_tranche_decision(
        target,
        assignment_confirmed=assignment_confirmed,
        persisted_qualifying=persisted_qualifying,
        persisted_contactable=persisted_contactable,
        budget_remaining=budget_remaining,
        current_tranche=current_tranche,
        refill_used=refill_used,
    )
    projection = target_stop_projection(
        target,
        assignment_confirmed,
        metric=metric,
        delivered=delivered,
        persisted_qualifying=persisted_qualifying,
        persisted_contactable=persisted_contactable,
        budget_remaining=budget_remaining,
        stop_reason=None if decision["admit"] else decision["reason"],
    )
    return {**decision, "stop": projection}
