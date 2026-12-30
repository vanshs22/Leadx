"""Durable client discovery-request workflow."""
from __future__ import annotations
import logging
from datetime import datetime, timezone
from typing import Optional
from uuid import uuid4
from app.memory.supabase_client import get_supabase
from app.integrations.prod.discovery_runtime import durable_identity, reserve_request_quota
from app.integrations.prod.quota import request_kind

logger = logging.getLogger("lead_engine.discovery_requests")


def _now():
    return datetime.now(timezone.utc).isoformat()


def create_request(*, tenant_id: str, vertical: str, locations: list[str], keywords: list[str],
                   requested_leads: int, offer_category: Optional[str] = None,
                   icp_id: Optional[str] = None, requested_by: Optional[str] = None) -> dict:
    sb = get_supabase()
    request_id = str(uuid4())
    identity = durable_identity(request_id=request_id, requested=requested_leads)
    reservation_id = str(uuid4())
    selection_plan = plan_discovery_request(
        vertical=vertical, locations=locations, keywords=keywords,
        requested_leads=requested_leads, offer_category=offer_category, icp_id=icp_id,
    )
    request_meta = {
        "submitted_at": _now(), "progress": identity["progress"],
        "reservation_id": reservation_id, "selection_plan": selection_plan,
    }
    row = {
        "id": request_id, "tenant_id": tenant_id, "icp_id": icp_id, "vertical": vertical,
        "locations": locations or [], "keywords": keywords or [],
        "offer_category": offer_category, "requested_leads": int(requested_leads or 0),
        "requested_by": requested_by, "status": "pending_approval",
        "mission_id": identity["mission_id"], "job_id": identity["job_id"],
        "reservation_id": reservation_id, "mode": identity["mode"],
        "settlement_key": identity["settlement_key"],
        "progress_total": identity["progress"]["total"], "progress_completed": 0,
        "progress_failed": 0, "progress_skipped": 0, "progress_remaining": identity["progress"]["remaining"],
        "meta": request_meta,
    }
    try:
        try:
            r = sb.table("discovery_requests").insert(row).execute().data or []
        except Exception as schema_error:
            # Older deployed databases predate the additive reservation/mission
            # columns. Preserve the client request in the legacy columns and
            # carry stable identity in meta until migrations are applied.
            logger.warning("discovery request additive schema unavailable; using legacy request columns: %s", type(schema_error).__name__)
            legacy = {
                "id": request_id, "tenant_id": tenant_id, "icp_id": icp_id,
                "vertical": vertical, "locations": locations or [], "keywords": keywords or [],
                "offer_category": offer_category, "requested_leads": int(requested_leads or 0),
                "requested_by": requested_by, "status": "pending_approval",
                "meta": {**request_meta, "mission_id": identity["mission_id"],
                         "job_id": identity["job_id"], "settlement_key": identity["settlement_key"]},
            }
            r = sb.table("discovery_requests").insert(legacy).execute().data or []
        if not r:
            raise RuntimeError("discovery request could not be created")
        reservation = reserve_request_quota(
            sb, reservation_id=reservation_id, tenant_id=tenant_id, request_id=request_id,
            amount=int(requested_leads or 0), settlement_key=identity["settlement_key"],
            kind=request_kind(sb, tenant_id, icp_id, offer_category),
        )
        if not reservation.get("ok"):
            spent = reservation.get("reason") == "quota_exhausted"
            sb.table("discovery_requests").update({"status": "failed", "rejection_reason": "quota_exhausted" if spent else "quota_reservation_unavailable"}).eq("id", request_id).execute()
            if spent:
                raise QuotaExhausted("quota_exhausted")
            raise RuntimeError("discovery quota reservation could not be persisted")
        row_out = dict(r[0])
        row_out.update({"reservation": reservation})
        return row_out
    except QuotaExhausted:
        raise
    except Exception as e:
        logger.exception("create_request failed: %s", e)
        raise


def list_requests(tenant_id: str, limit: int = 50) -> list[dict]:
    try:
        return (
            get_supabase()
            .table("discovery_requests")
            .select("*")
            .eq("tenant_id", tenant_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
            .data
            or []
        )
    except Exception as e:
        logger.warning("list_requests failed (returning []): %s", e)
        return []


def transition_request(*, sb, request_id: str, decision: str, actor: str,
                       reason: str = "", approved_leads: int | None = None,
                       now: str | None = None) -> dict:
    """Perform an authorized discovery decision exactly once.

    The production path is the transaction-backed CAS RPC.  The fallback is
    deliberately status-filtered and verifies the returned row, so old local
    schemas cannot turn a duplicate decision into executable work.  Approval
    never settles quota; rejection/expiry settle by the request's stable key.
    """
    decision = str(decision or "").strip().lower()
    if decision not in {"approve", "reject", "expire"}:
        return {"ok": False, "reason": "invalid_decision"}
    when = now or _now()
    actor = (str(actor or "").strip() or "unknown")[:200]
    try:
        response = sb.rpc("leadx_transition_discovery_request", {
            "p_request_id": request_id, "p_decision": decision,
            "p_actor": actor, "p_reason": reason or "",
            "p_approved_leads": approved_leads, "p_now": when,
        }).execute()
        data = getattr(response, "data", None)
        if isinstance(data, dict) and data:
            return data
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
    except Exception:
        logger.debug("approval CAS RPC unavailable; using compatibility CAS", exc_info=True)

    rows = (sb.table("discovery_requests").select("*").eq("id", str(request_id))
            .eq("status", "pending_approval").limit(1).execute().data or [])
    if not rows:
        existing = (sb.table("discovery_requests").select("status").eq("id", str(request_id))
                    .limit(1).execute().data or [])
        return {"ok": False, "reason": "not_found" if not existing else "already_decided",
                "status": existing[0].get("status") if existing else None}
    request = rows[0]
    if decision == "approve":
        approved = max(1, int(approved_leads or request.get("requested_leads") or 0))
        if approved > int(request.get("requested_leads") or approved):
            return {"ok": False, "reason": "invalid_approved_leads"}
        status = "approved"
        patch = {"status": status, "approved_leads": approved,
                 "admin_reason": (reason or "")[:1000], "approved_by": actor,
                 "approved_at": when, "decision_actor": actor,
                 "decision_at": when, "updated_at": when, "transition_error": None}
    else:
        status = "expired" if decision == "expire" else "rejected"
        patch = {"status": status, "rejection_reason": (reason or status)[:1000],
                 "decision_actor": actor, "decision_at": when,
                 "updated_at": when, "transition_error": None}
    updated = (sb.table("discovery_requests").update(patch).eq("id", str(request_id))
               .eq("status", "pending_approval").execute().data or [])
    if not updated:
        return {"ok": False, "reason": "already_decided"}
    result = {"ok": True, "status": status, "request": {**request, **patch}, "released": 0}
    if decision != "approve" and request.get("reservation_id"):
        from app.integrations.prod.discovery_runtime import settle_reservation
        reserved = int(request.get("requested_leads") or 0)
        settled = settle_reservation(
            sb, reservation_id=str(request["reservation_id"]),
            tenant_id=str(request["tenant_id"]),
            settlement_key=f"discovery:{request_id}:{status}", billable=0,
            reserved=reserved,
        )
        if not settled.ok:
            # Preserve terminal state and make the settlement failure explicit;
            # the keyed settlement remains retryable and cannot double-release.
            sb.table("discovery_requests").update({
                "transition_error": settled.reason or "reservation_release_failed",
                "updated_at": _now(),
            }).eq("id", str(request_id)).eq("status", status).execute()
            result.update({"ok": False, "reason": "settlement_failed", "recoverable": True})
        else:
            result["released"] = settled.released
    return result


class QuotaExhausted(Exception):
    """The customer has fewer leads of this kind left than the request asks for."""


MAX_ACTIVE_REQUESTS = 5
HOLD_MESSAGES = {
    "operator_reviewed": "Your request is with our team. They check it before it starts.",
    "too_many_requests": f"You have {MAX_ACTIVE_REQUESTS} requests running. Our team will look at this one.",
}


def hold_reason(sb, tenant_id: str, plan: str | None) -> str | None:
    """Why a new request waits for an operator instead of starting by itself. Quota is already reserved; a workspace needs a confirmed email to exist."""
    from app.core.plans import plan_spec
    if plan_spec(plan).get("operator_reviewed"):
        return "operator_reviewed"
    active = sb.table("discovery_requests").select("id").eq("tenant_id", tenant_id).in_("status", ["approved", "queued", "running"]).limit(MAX_ACTIVE_REQUESTS).execute().data or []
    return "too_many_requests" if len(active) >= MAX_ACTIVE_REQUESTS else None


def insert_icp(sb, row: dict, require_need: bool) -> list[dict]:
    """Save an audience. Proof is the default in the database, so only False is written."""
    if require_need:
        return sb.table("icp_profiles").insert(row).execute().data or []
    try:
        return sb.table("icp_profiles").insert({**row, "require_need": False}).execute().data or []
    except Exception as exc:
        if "require_need" not in str(exc):
            raise
        logger.warning("icp_profiles.require_need is missing; this audience asks for proof until migration 20261230000100 is applied")
        return sb.table("icp_profiles").insert(row).execute().data or []


def find_or_create_icp(sb, tenant_id: str, *, vertical: str, geos: list[str], keywords: list[str], offer: str, exclusivity: str = "shared", name: str | None = None, require_need: bool = True) -> str | None:
    """``require_need`` False: leads of this audience need no proof and use the verified quota."""
    rows = sb.table("icp_profiles").select("*").eq("tenant_id", tenant_id).eq("vertical", vertical).eq("active", True).limit(50).execute().data or []
    for row in rows:
        if (row.get("offer_category") or "").lower() == offer and (row.get("exclusivity") or "shared").lower() == exclusivity and ("require_need" not in row or (row["require_need"] is not False) == require_need) and set(row.get("geo") or []) == set(geos):
            return row.get("id")
    created = insert_icp(sb, {"tenant_id": tenant_id, "name": name or f"{vertical} — {', '.join(geos[:2]) or 'search'}", "vertical": vertical, "geo": geos,
                                               "keywords": keywords, "offer_category": offer, "exclusivity": exclusivity, "active": True}, require_need)
    return created[0]["id"] if created else None


def start(sb, tenant_id: str, plan: str | None, *, actor: str, amount: int, **wanted) -> dict:
    """Reserve quota, then start the request, or hold it for an operator. Raises QuotaExhausted, or RuntimeError when the queue is down."""
    req = create_request(tenant_id=tenant_id, requested_leads=amount, requested_by=actor, **wanted)
    held = hold_reason(sb, tenant_id, plan)
    if held:
        sb.table("discovery_requests").update({"meta": {**(req.get("meta") or {}), "hold_reason": held}}).eq("id", req["id"]).execute()
        return {"ok": True, "held": held, "request": req, "job_id": None}
    return {"held": None, **approve_and_queue(sb=sb, request_id=req["id"], approved_leads=amount, actor=f"auto:{actor}", reason="within plan quota")}


def approve_and_queue(*, sb, request_id: str, approved_leads: int, actor: str, reason: str) -> dict:
    """Approve one waiting request and hand it to the worker queue. Used by operators and by requests that start by themselves.

    Returns the refusal of ``transition_request`` as it is; raises RuntimeError when the queue does not take the job, after giving the quota back."""
    decision = transition_request(sb=sb, request_id=request_id, decision="approve", actor=actor, reason=reason, approved_leads=approved_leads)
    if not decision.get("ok"):
        return decision
    req = decision.get("request") or {}
    approved = int(req.get("approved_leads") or approved_leads)
    now = req.get("decision_at") or _now()
    from app.integrations.prod import jobs
    import app.integrations.prod.job_handlers  # noqa: F401
    payload = {
        "tenant_id": req["tenant_id"], "icp_id": req.get("icp_id"),
        "industry": req["vertical"], "locations": req.get("locations") or [],
        "queries": req.get("keywords") or [], "allow_tier_b": True, "deliver": True,
        "include_linkedin": True, "include_instagram": True,
        "include_yelp": True, "include_facebook": True,
        "social_limit_per_source": 15,
        "target_new_leads": approved, "max_assignments": approved,
        "exhaustive_discovery": False,
        "discovery_request_id": request_id,
    }
    try:
        handoff = jobs.submit(
            "pipeline.run", payload, tenant_id=req["tenant_id"],
            idempotency_key=f"discovery-request:{request_id}",
            operation_kind="pipeline.run", actor_scope=actor,
            created_by="discovery-approval", provider_required=True,
            max_attempts=1,
        )
        job_id = jobs.accepted_job_id(handoff)
        updated = (sb.table("discovery_requests").update({"status": "queued", "job_id": job_id, "updated_at": now})
                   .eq("id", request_id).eq("status", "approved").execute().data or [])
        if not updated:
            raise RuntimeError("approved discovery request could not be queued")
    except Exception as exc:
        # Queue handoff is after approval persistence. A keyed settlement releases
        # the reservation once; no provider work is started by this failure path.
        try:
            from app.integrations.prod.discovery_runtime import settle_reservation
            reservation_id = req.get("reservation_id")
            if reservation_id:
                settled = settle_reservation(
                    sb, reservation_id=str(reservation_id), tenant_id=str(req["tenant_id"]),
                    settlement_key=f"discovery:{request_id}:queue-failure", billable=0,
                    reserved=approved,
                )
                if not settled.ok:
                    raise RuntimeError(settled.reason or "reservation_release_failed")
            sb.table("discovery_requests").update({
                "status": "failed", "rejection_reason": str(exc)[:1000],
                "transition_error": "durable_queue_unavailable", "updated_at": now,
            }).eq("id", request_id).eq("status", "approved").execute()
        except Exception:
            logger.exception("discovery queue handoff/release failed request_id=%s", request_id)
        raise RuntimeError("discovery_queue_unavailable") from exc
    return {"ok": True, "request": {**req, "status": "queued", "job_id": job_id}, "job_id": job_id, "approved": approved}


def expire_pending_requests(*, sb, limit: int = 100, actor: str = "approval-expiry") -> dict:
    """Expire only due pending requests; each CAS can win once."""
    now = _now()
    rows = (sb.table("discovery_requests").select("id").eq("status", "pending_approval")
            .lte("expires_at", now).limit(max(1, min(int(limit or 100), 500))).execute().data or [])
    expired = released = failed = 0
    for row in rows:
        result = transition_request(sb=sb, request_id=str(row["id"]), decision="expire", actor=actor, now=now)
        if result.get("ok"):
            expired += 1
            released += int(result.get("released") or 0)
        else:
            failed += 1
    return {"ok": failed == 0, "expired": expired, "released": released, "failed": failed}


def withdraw_request(*, sb, request_id: str, tenant_id: str, actor: str, reason: str = "client_withdrawal") -> dict:
    """Withdraw one tenant request and settle unused reservation exactly once."""
    active = {"pending_approval", "approved", "queued", "running"}
    rows = (sb.table("discovery_requests").select("*").eq("id", str(request_id)).eq("tenant_id", str(tenant_id)).limit(1).execute().data or [])
    if not rows:
        return {"ok": False, "reason": "not_found"}
    request = rows[0]
    current = str(request.get("status") or "").lower()
    if current not in active:
        return {"ok": False, "reason": "not_withdrawable", "status": current}
    now = _now()
    meta = request.get("meta") if isinstance(request.get("meta"), dict) else {}
    job_id = str(request.get("job_id") or meta.get("job_id") or "") or None
    reservation_id = str(request.get("reservation_id") or meta.get("reservation_id") or "") or None
    requested = int(request.get("approved_leads") or request.get("requested_leads") or 0)
    committed = min(requested, max(0, int(request.get("assigned_count") or 0)))
    updated = (sb.table("discovery_requests").update({
        "status": "cancelled", "rejection_reason": str(reason or "client_withdrawal")[:1000],
        "decision_actor": str(actor or "tenant")[:200], "decision_at": now, "updated_at": now,
        "terminal_reason": "client_withdrawal",
    }).eq("id", str(request_id)).eq("tenant_id", str(tenant_id)).in_("status", list(active)).execute().data or [])
    if not updated:
        return {"ok": False, "reason": "already_decided", "status": current}
    cancelled_job = None
    if job_id:
        from app.integrations.prod import jobs
        cancelled_job = jobs.cancel_job(job_id, actor=actor, reason="client_withdrawal", operation_id=f"withdraw:{request_id}")
    settled = None
    if reservation_id:
        from app.integrations.prod.discovery_runtime import settle_reservation
        settled = settle_reservation(
            sb, reservation_id=reservation_id, tenant_id=str(tenant_id),
            settlement_key=f"discovery:{request_id}:withdrawal", billable=committed, reserved=requested,
        )
        if not settled.ok:
            sb.table("discovery_requests").update({"transition_error": settled.reason or "settlement_failed", "updated_at": _now()}).eq("id", str(request_id)).eq("status", "cancelled").execute()
            return {"ok": False, "reason": "settlement_failed", "recoverable": True, "status": "cancelled"}
    return {"ok": True, "status": "cancelled", "released": int(getattr(settled, "released", 0) or 0) if settled else max(0, requested - committed), "committed": committed, "job": cancelled_job}


def plan_discovery_request(
    *,
    vertical: str,
    locations: list[str] | None = None,
    keywords: list[str] | None = None,
    requested_leads: int,
    offer_category: Optional[str] = None,
    icp_id: Optional[str] = None,
    enabled_sources: dict[str, bool] | None = None,
    local_validation: bool = False,
) -> dict:
    """Return the pure normalized plan without starting discovery or providers."""
    from app.integrations.prod.lead_selection_planner import build_normalized_plan
    return build_normalized_plan(
        target=requested_leads,
        vertical=vertical,
        locations=locations or [],
        keywords=keywords or [],
        parent_icp={"id": icp_id, "offer_category": offer_category} if icp_id or offer_category else None,
        enabled_sources=enabled_sources,
        local_validation=local_validation,
    )
