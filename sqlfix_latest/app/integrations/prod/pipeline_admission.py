"""May a new run start, and in what state is an old one. Moved out of ``pipeline`` unchanged."""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("lead_engine.pipeline")


class FreshRunAdmissionError(RuntimeError):
    """A run/job identity cannot safely enter pipeline execution."""

    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


_TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "partial", "cancelled"})


_ACTIVE_RUN_STATUSES = frozenset({"queued", "running"})


def classify_run_state(run: Optional[dict], *, now: datetime | None = None) -> str:
    """Classify durable run visibility without treating a stale row as healthy."""
    if not run:
        return "missing"
    status = str(run.get("status") or "").lower()
    if status in _TERMINAL_RUN_STATUSES:
        return "terminal"
    if status == "queued":
        return "queued"
    if status != "running":
        return "invalid"
    if not run.get("worker_id") and not run.get("locked_by") and not run.get("lease_expires_at"):
        return "stale"
    expires = run.get("lease_expires_at")
    if expires:
        try:
            stamp = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if stamp <= (now or datetime.now(timezone.utc)):
                return "stale"
        except (TypeError, ValueError):
            return "stale"
    return "running"


_FENCE_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}


def _execution_allows_write(execution_context: Optional[dict]) -> bool:
    """Fence handler writes after cancellation, lease loss, or reset."""
    context = execution_context or {}
    event = context.get("cancellation_event")
    if event is not None and event.is_set():
        return False
    job_id = str(context.get("job_id") or "")
    if not job_id:
        return True
    # The fence is read on every write (hundreds per run). It only changes on cancel/lease loss, so a one-second cache
    # keeps the guarantee within a second while removing most of the reads. A False answer is final for the job.
    key = (job_id, str(context.get("worker_id") or ""))
    now = time.monotonic()
    hit = _FENCE_CACHE.get(key)
    if hit and (not hit[1] or now < hit[0]):
        return hit[1]
    try:
        from app.integrations.prod import jobs
        allowed = bool(jobs.execution_fence(job_id, worker_id=context.get("worker_id"), tenant_id=context.get("tenant_id")))
    except Exception:
        # A fence read failure must fail closed for a durable worker.
        return False
    _FENCE_CACHE[key] = (now + float(os.getenv("LEADX_FENCE_TTL_SECONDS", "1.0")), allowed)
    if len(_FENCE_CACHE) > 2000:
        _FENCE_CACHE.clear()
    return allowed


def validate_fresh_run_admission(
    run_id: str,
    tenant_id: str,
    existing_run: Optional[dict] = None,
    *,
    job_row: Optional[dict] = None,
    execution_context: Optional[dict] = None,
) -> None:
    """Enforce identity, tenant, terminal, and reset-lease admission rules."""
    if not str(run_id or "").strip() or not str(tenant_id or "").strip():
        raise FreshRunAdmissionError("run and tenant identity are required", code="missing_identity")
    context = execution_context or {}
    context_job_id = str(context.get("job_id") or "")
    context_tenant = str(context.get("tenant_id") or "")
    if context_job_id and job_row is not None and context_job_id != str(job_row.get("id") or ""):
        raise FreshRunAdmissionError("job identity mismatch", code="job_identity_mismatch")
    context_worker = str(context.get("worker_id") or "")
    if context_worker and job_row is not None and job_row.get("locked_by") and context_worker != str(job_row.get("locked_by")):
        raise FreshRunAdmissionError("worker lease belongs to another worker", code="worker_lease_mismatch")
    if context_job_id and job_row is None and context_job_id != str(run_id):
        raise FreshRunAdmissionError("job/run identity mismatch", code="run_identity_mismatch")
    if context_tenant and context_tenant != str(tenant_id):
        raise FreshRunAdmissionError("job/run tenant mismatch", code="tenant_mismatch")

    if existing_run is not None:
        if str(existing_run.get("id") or run_id) != str(run_id):
            raise FreshRunAdmissionError("run identity mismatch", code="run_identity_mismatch")
        if str(existing_run.get("tenant_id") or "") != str(tenant_id):
            raise FreshRunAdmissionError("pipeline run belongs to a different tenant", code="tenant_mismatch")
        status = str(existing_run.get("status") or "").lower()
        if status in _TERMINAL_RUN_STATUSES:
            raise FreshRunAdmissionError("pipeline run is terminal; use a new run id", code="terminal_run")
        if status and status not in _ACTIVE_RUN_STATUSES:
            raise FreshRunAdmissionError("pipeline run is not admissible", code="invalid_run_status")
        if status == "running" and job_row is None and not context_job_id:
            raise FreshRunAdmissionError("running pipeline has no visible worker lease", code="stale_run")

    if job_row is not None:
        if str(job_row.get("tenant_id") or "") != str(tenant_id):
            raise FreshRunAdmissionError("pipeline job belongs to a different tenant", code="tenant_mismatch")
        job_status = str(job_row.get("status") or "").lower()
        if job_status not in _ACTIVE_RUN_STATUSES:
            raise FreshRunAdmissionError("reset or terminal job cannot be claimed", code="reset_work_not_claimable")
        if job_status == "running" and not str(job_row.get("locked_by") or ""):
            raise FreshRunAdmissionError("running job has no owner lease", code="missing_lease_owner")
