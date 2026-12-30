"""Durable tenant email sequences backed by Amazon SES when configured.

A sequence is deliberately separate from the provider: the database owns the
state machine, while SES owns transport. Every step is claimed before send,
has a durable idempotency record, and advances only after the provider accepts
the message. Replies, opt-outs, hard bounces and complaints stop future steps.
"""
from __future__ import annotations

from app.services.aio import aexec, offload, to_async
import asyncio
import hashlib
import logging
import os
import socket
from datetime import datetime, timedelta, timezone, time
from typing import Optional
from zoneinfo import ZoneInfo

from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.sequences")
_WORKER_ID = f"sequence:{socket.gethostname()}:{os.getpid()}"
_FROM_CACHE: dict[str, str] = {}
# Campaign cap: 1 first email + 3 follow-ups, follow-ups at least 3 days apart.
MAX_CAMPAIGN_STEPS = 4
MIN_FOLLOWUP_GAP_DAYS = 3


def _sb():
    return get_supabase()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


@to_async
def create_sequence(tenant_id: str, name: str, steps: list[dict]) -> dict:
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "sequence_name_required"}
    if not steps:
        return {"ok": False, "error": "sequence_has_no_steps"}
    if len(steps) > 30:
        return {"ok": False, "error": "too_many_steps", "max_steps": 30}

    normalized = []
    for i, step in enumerate(steps, 1):
        subject = str(step.get("subject") or "").strip()
        body_html = str(step.get("body_html") or "").strip()
        if not subject or not body_html:
            return {"ok": False, "error": f"invalid_step_{i}"}
        delay = int(step.get("delay_days", 0 if i == 1 else 3))
        if delay < 0 or delay > 365:
            return {"ok": False, "error": f"invalid_delay_step_{i}"}
        normalized.append({
            "step_number": i,
            "delay_days": delay,
            "subject": subject,
            "body_html": body_html,
            "body_text": str(step.get("body_text") or ""),
        })

    _add_optional_columns(normalized, steps)
    sb = _sb()
    seq_rows = sb.table("email_sequences").insert({
        "tenant_id": tenant_id, "name": name, "status": "active",
    }).execute().data or []
    if not seq_rows:
        return {"ok": False, "error": "sequence_create_failed"}
    seq = seq_rows[0]
    try:
        sb.table("email_sequence_steps").insert([
            {"sequence_id": seq["id"], **row} for row in normalized
        ]).execute()
    except Exception:
        # Do not leave a half-created sequence that looks usable.
        try:
            sb.table("email_sequences").delete().eq("id", seq["id"]).execute()
        except Exception:
            logger.exception("sequence rollback failed")
        raise
    return {"ok": True, **seq, "steps": normalized}


CONDITIONS = ("has_website", "no_website", "low_rating", "few_reviews")


def _add_optional_columns(rows: list[dict], steps: list[dict]) -> None:
    """Give every row a column only when some step uses it, so sequences still save before the database file is applied."""
    for name in ("subject_b", "only_if"):
        values = [str(step.get(name) or "").strip() or None for step in steps]
        if name == "only_if":
            values = [v if v in CONDITIONS else None for v in values]
        if any(values):
            for row, value in zip(rows, values):
                row[name] = value


def step_applies(only_if: Optional[str], lead: dict) -> bool:
    """Whether a step limited to some leads is meant for this one."""
    if only_if == "has_website":
        return bool(lead.get("website"))
    if only_if == "no_website":
        return not lead.get("website")
    if only_if == "low_rating":
        return lead.get("google_rating") is not None and float(lead["google_rating"]) < 4.0
    if only_if == "few_reviews":
        return int(lead.get("review_count") or 0) < 20
    return True


def pick_winner(first: Optional[dict], second: Optional[dict]) -> Optional[str]:
    """The better subject once both had a fair run and one is clearly ahead on replies, else None."""
    if not first or not second or min(first["sent"], second["sent"]) < 50:
        return None
    best, other = sorted((first, second), key=lambda r: -r["replied"] / r["sent"])
    if best["replied"] >= 3 and best["replied"] / best["sent"] >= 1.5 * other["replied"] / other["sent"]:
        return best["subject"]
    return None


def _winner(tenant_id: str, sequence_id: str, step: dict) -> Optional[str]:
    try:
        sb = _sb()
        # shortcut: judged on the latest 400 enrollments, so the query address stays short.
        rows = (sb.table("email_sequence_enrollments").select("id,assignment_id,status").eq("tenant_id", tenant_id)
                .eq("sequence_id", sequence_id).order("updated_at", desc=True).limit(400).execute().data or [])
        stats = {r["subject"]: r for r in sequence_stats(sb, tenant_id, rows)["subjects"] if r["step"] == int(step["step_number"])}
        return pick_winner(stats.get(step["subject"]), stats.get(step["subject_b"]))
    except Exception as exc:  # no verdict: keep testing both
        logger.debug("subject winner not judged: %s", type(exc).__name__)
        return None


def _variant(step: dict, enrollment_id: str) -> dict:
    """Half of the enrollments get the second subject; the same enrollment always gets the same one."""
    if step.get("subject_b") and hashlib.sha256(f"{enrollment_id}:{step.get('step_number')}".encode()).digest()[0] % 2:
        return {**step, "subject": step["subject_b"]}
    return step


@to_async
def update_sequence(tenant_id: str, sequence_id: str, name: str, steps: list[dict]) -> dict:
    """Replace a sequence definition only after validating every step."""
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "sequence_name_required"}
    if not steps:
        return {"ok": False, "error": "sequence_has_no_steps"}
    if len(steps) > 30:
        return {"ok": False, "error": "too_many_steps", "max_steps": 30}
    normalized = []
    for i, step in enumerate(steps, 1):
        subject = str(step.get("subject") or "").strip()
        body_html = str(step.get("body_html") or "").strip()
        if not subject or not body_html:
            return {"ok": False, "error": f"invalid_step_{i}"}
        delay = int(step.get("delay_days", 0 if i == 1 else 3))
        if delay < 0 or delay > 365:
            return {"ok": False, "error": f"invalid_delay_step_{i}"}
        normalized.append({"step_number": i, "delay_days": delay, "subject": subject, "body_html": body_html, "body_text": str(step.get("body_text") or "")})
    _add_optional_columns(normalized, steps)
    sb = _sb()
    existing = sb.table("email_sequences").select("*").eq("id", sequence_id).eq("tenant_id", tenant_id).limit(1).execute().data or []
    if not existing:
        return {"ok": False, "error": "sequence_not_found"}
    updated = sb.table("email_sequences").update({"name": name, "updated_at": _iso(_now())}).eq("id", sequence_id).eq("tenant_id", tenant_id).execute().data or []
    if not updated:
        return {"ok": False, "error": "sequence_update_conflict"}
    # Overwrite first, then drop the extra tail: a failure in between never leaves a live sequence without steps.
    sb.table("email_sequence_steps").upsert([{"sequence_id": sequence_id, **row} for row in normalized], on_conflict="sequence_id,step_number").execute()
    sb.table("email_sequence_steps").delete().eq("sequence_id", sequence_id).gt("step_number", len(normalized)).execute()
    for column in ("subject_b", "only_if"):
        if column not in normalized[0]:
            try:  # clear values that were removed; the column is missing until its database file is applied
                sb.table("email_sequence_steps").update({column: None}).eq("sequence_id", sequence_id).execute()
            except Exception as exc:
                logger.debug("%s not cleared: %s", column, type(exc).__name__)
    return {"ok": True, **updated[0], "steps": normalized, "authoritative": True}


@to_async
def delete_sequence(tenant_id: str, sequence_id: str) -> dict:
    """Delete only a tenant-owned sequence; its steps/enrollments cascade."""
    sb = _sb()
    existing = sb.table("email_sequences").select("id,status").eq("id", sequence_id).eq("tenant_id", tenant_id).limit(1).execute().data or []
    if not existing:
        return {"ok": False, "error": "sequence_not_found"}
    sb.table("email_sequences").delete().eq("id", sequence_id).eq("tenant_id", tenant_id).execute()
    return {"ok": True, "deleted": sequence_id, "authoritative": True}



@to_async
def enroll_leads(tenant_id: str, sequence_id: str, assignment_ids: list[str], campaign_id: Optional[str] = None, ai_copy_enabled: bool = False) -> dict:
    sb = _sb()
    # Verify ownership before touching enrollments.
    seq = sb.table("email_sequences").select("id,status").eq("id", sequence_id).eq("tenant_id", tenant_id).limit(1).execute().data or []
    if not seq or seq[0].get("status") != "active":
        return {"ok": False, "error": "sequence_not_found_or_inactive"}
    steps = sb.table("email_sequence_steps").select("step_number,delay_days").eq("sequence_id", sequence_id).order("step_number").execute().data or []
    if not steps:
        return {"ok": False, "error": "sequence_has_no_steps"}
    first_delay = int(steps[0].get("delay_days") or 0)
    next_send = _now() + timedelta(days=first_delay)
    enrolled = skipped = 0
    for aid in list(dict.fromkeys(assignment_ids or [])):
        try:
            owned = (sb.table("lead_assignments").select("id")
                     .eq("id", aid).eq("tenant_id", tenant_id).limit(1).execute().data or [])
            if not owned:
                skipped += 1
                continue
            active_other = (sb.table("email_sequence_enrollments")
                .select("id,sequence_id,status")
                .eq("tenant_id", tenant_id).eq("assignment_id", aid)
                .in_("status", ["active", "sending"])
                .limit(10).execute().data or [])
            if any(str(row.get("sequence_id")) != str(sequence_id) for row in active_other):
                skipped += 1
                continue
            existing = sb.table("email_sequence_enrollments").select("id,status").eq("tenant_id", tenant_id).eq("sequence_id", sequence_id).eq("assignment_id", aid).limit(1).execute().data or []
            if existing and existing[0].get("status") in {"active", "sending"}:
                skipped += 1
                continue
            sb.table("email_sequence_enrollments").upsert({
                "tenant_id": tenant_id, "sequence_id": sequence_id,
                "assignment_id": aid, "current_step": 0, "status": "active",
                "next_send_at": _iso(next_send), "deferred_reason": None,
                "locked_at": None, "locked_by": None, "last_error": None,
                "campaign_id": campaign_id, "ai_copy_enabled": bool(ai_copy_enabled),
            }, on_conflict="sequence_id,assignment_id").execute()
            enrolled += 1
        except Exception:
            logger.warning("enroll failed for assignment %s", aid, exc_info=True)
            skipped += 1
    return {"ok": True, "enrolled": enrolled, "skipped": skipped}


@to_async
def _campaign_policy(campaign_id: Optional[str]) -> dict:
    policy = {
        "stop_on_reply": True,
        "stop_on_optout": True,
        "auto_followup": True,
        "require_verified_email": True,
        "send_window_start": "09:00",
        "send_window_end": "17:00",
        "timezone": "UTC",
        "auto_send": False,
        "exclude_eu_uk": True,
    }
    if not campaign_id:
        return policy
    try:
        rows = (_sb().table("autonomous_campaigns")
                .select("stop_on_reply,stop_on_optout,auto_followup,require_verified_email,send_window_start,send_window_end,timezone,auto_send,exclude_eu_uk")
                .eq("id", campaign_id).limit(1).execute().data or [])
        if rows:
            policy.update({k: rows[0].get(k) for k in policy if rows[0].get(k) is not None})
    except Exception:
        logger.warning("campaign policy lookup failed for %s", campaign_id, exc_info=True)
    return policy


def _inside_campaign_window(policy: dict) -> bool:
    try:
        local = _now().astimezone(ZoneInfo(str(policy.get("timezone") or "UTC")))
        start = time.fromisoformat(str(policy.get("send_window_start") or "09:00")[:8])
        end = time.fromisoformat(str(policy.get("send_window_end") or "17:00")[:8])
        current = local.time().replace(tzinfo=None)
        if start <= end:
            return start <= current <= end
        return current >= start or current <= end
    except Exception:
        return True


@to_async
def _reply_requires_stop(tenant_id: str, assignment_id: str, stop_on_reply: bool = True) -> bool:
    rows = (_sb().table("email_replies").select("category")
            .eq("tenant_id", tenant_id).eq("assignment_id", assignment_id).limit(50)
            .execute().data or [])
    # Any reply from a person stops the sequence: "question" and "unclassified" used to keep sending follow-ups to someone
    # who had already answered. Out-of-office and bounce notices are machine mail and do not count as a reply.
    human = [r for r in rows if str(r.get("category") or "").lower() not in {"auto_reply", "bounce", "hard_bounce", "soft_bounce"}]
    return any(r.get("category") == "opt_out" or stop_on_reply for r in human)


def sequence_stats(sb, tenant_id: str, enrollments: list[dict]) -> dict:
    """Outcome rates per sequence, judged on contacted leads: replies are the signal that matters (opens are unreliable)."""
    ids = [e["id"] for e in enrollments if e.get("id")]
    sends = (sb.table("email_sequence_sends").select("enrollment_id,step_number,subject").in_("enrollment_id", ids).eq("status", "sent").execute().data or []) if ids else []
    contacted = {r["enrollment_id"] for r in sends}
    assignments = {e["assignment_id"] for e in enrollments if e.get("id") in contacted and e.get("assignment_id")}
    replies = (sb.table("email_replies").select("assignment_id,category").eq("tenant_id", tenant_id)
               .in_("assignment_id", sorted(assignments)).execute().data or []) if assignments else []
    human = [r for r in replies if str(r.get("category") or "") not in {"auto_reply", "bounce", "hard_bounce", "soft_bounce"}]
    replied = {r["assignment_id"] for r in human}
    positive = {r["assignment_id"] for r in human if r.get("category") == "positive"}
    bounced = sum(1 for e in enrollments if e.get("status") == "stopped_bounce")
    n = len(contacted)
    pct = lambda x: round(100 * x / n, 1) if n else None  # noqa: E731
    who = {e["id"]: e.get("assignment_id") for e in enrollments if e.get("id")}
    subjects: dict[tuple, list] = {}
    for send in sends:
        row = subjects.setdefault((send.get("step_number") or 0, send.get("subject") or ""), [0, 0])
        row[0] += 1
        row[1] += who.get(send.get("enrollment_id")) in replied
    return {"subjects": [{"step": k[0], "subject": k[1], "sent": v[0], "replied": v[1]} for k, v in sorted(subjects.items())],
            "sent": len(sends), "contacted": n, "replied": len(replied), "positive": len(positive), "bounced": bounced,
            "reply_rate": pct(len(replied)), "positive_rate": pct(len(positive)), "bounce_rate": pct(bounced)}


async def _thread_of_first_email(enrollment_id: str, tenant_id: str) -> tuple[Optional[str], dict]:
    """("Re: <first subject>", In-Reply-To/References headers) so follow-ups land in the same conversation as the first email.

    Sent as separate threads, each follow-up looked like a new cold email and lost the context of the first one."""
    from app.integrations.prod.email_outreach import rfc_message_id
    first = ((await aexec(_sb().table("email_sequence_sends").select("provider,provider_id").eq("enrollment_id", enrollment_id)
              .eq("step_number", 1).eq("status", "sent").limit(1))).data or [])
    if not first or not first[0].get("provider_id"):
        return None, {}
    pid = str(first[0]["provider_id"])
    sent = ((await aexec(_sb().table("email_sends").select("subject").eq("tenant_id", tenant_id).eq("provider_id", pid).limit(1))).data or [])
    subject = str((sent[0] if sent else {}).get("subject") or "").strip()
    mid = await rfc_message_id(str(first[0].get("provider") or ""), pid)
    if subject and not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    return (subject or None), ({"In-Reply-To": mid, "References": mid} if mid else {})


@to_async
def _lead_for_assignment(assignment_id: str) -> dict:
    try:
        a = _sb().table("lead_assignments").select("lead_id").eq("id", assignment_id).limit(1).execute().data or []
        if not a:
            return {}
        rows = (_sb().table("leads_global").select("*").eq("id", a[0]["lead_id"]).limit(1).execute().data or [])
        return rows[0] if rows else {}
    except Exception:
        return {}


def _defer(enrollment_id: str, until: str, reason: str) -> None:
    try:
        _sb().table("email_sequence_enrollments").update({
            "status": "active", "next_send_at": until,
            "deferred_reason": reason, "locked_at": None, "locked_by": None,
        }).eq("id", enrollment_id).eq("status", "sending").execute()
    except Exception:
        logger.warning("defer failed for enrollment %s", enrollment_id, exc_info=True)


def _claim(enrollment_id: str) -> bool:
    """CAS claim. Multiple workers may read the same due row, but only the
    worker that changes active -> sending receives the send right."""
    try:
        _sb().table("email_sequence_enrollments").update({
            "status": "sending", "locked_at": _iso(_now()), "locked_by": _WORKER_ID,
        }).eq("id", enrollment_id).eq("status", "active").execute()
        rows = (_sb().table("email_sequence_enrollments")
                .select("id")
                .eq("id", enrollment_id)
                .eq("status", "sending")
                .eq("locked_by", _WORKER_ID)
                .limit(1).execute().data or [])
        return bool(rows)
    except Exception:
        return False


def _release_failure(enrollment_id: str, error: str, retry_after: Optional[str] = None) -> None:
    payload = {
        "status": "active", "locked_at": None, "locked_by": None,
        "last_error": (error or "send_failed")[:1000],
    }
    if retry_after:
        payload["next_send_at"] = retry_after
    _sb().table("email_sequence_enrollments").update(payload).eq("id", enrollment_id).eq("status", "sending").execute()


def _record_step_start(enr: dict, step_number: int, to_email: str, subject: str) -> Optional[str]:
    key = f"sequence:{enr['id']}:step:{step_number}"
    try:
        existing = (_sb().table("email_sequence_sends").select("id,status,provider_id")
                    .eq("enrollment_id", enr["id"]).eq("step_number", step_number).limit(1)
                    .execute().data or [])
        if existing:
            return None
        rows = _sb().table("email_sequence_sends").insert({
            "enrollment_id": enr["id"], "tenant_id": enr["tenant_id"],
            "assignment_id": enr["assignment_id"], "campaign_id": enr.get("campaign_id"), "step_number": step_number,
            "idempotency_key": key, "status": "sending", "to_email": to_email,
            "subject": subject[:300],
        }).execute().data or []
        return rows[0]["id"] if rows else None
    except Exception as exc:
        logger.info("sequence step already claimed: %s", exc)
        return None


def _finish_step(send_id: str, result: dict) -> None:
    _sb().table("email_sequence_sends").update({
        "status": "sent" if result.get("ok") or result.get("uncertain") else "failed",
        "provider": result.get("provider"), "provider_id": result.get("provider_id") or result.get("id"),
        "error": (result.get("error") or "")[:1000] or None,
        "sent_at": _iso(_now()) if result.get("ok") or result.get("uncertain") else None,
    }).eq("id", send_id).execute()


async def reap_stuck_sending(older_than_minutes: int = 15, limit: int = 200) -> dict:
    """Recover enrollments a crashed worker left in 'sending'.

    A worker claims an enrollment (active -> sending) before the provider call. If it dies in between, nothing ever moved it back, so the
    lead was stranded. Safe resolution, decided by the durable send record: sent -> advance exactly as the happy path would (never send
    again); sending or none -> release to active so the unique per-step record keeps the retry idempotent."""
    sb = _sb()
    cutoff = _iso(_now() - timedelta(minutes=max(1, int(older_than_minutes))))
    stuck = ((await aexec(sb.table("email_sequence_enrollments").select("id,sequence_id,current_step,campaign_id,locked_at")
              .eq("status", "sending").lt("locked_at", cutoff).limit(max(1, min(int(limit), 1000))))).data or [])
    released = advanced = 0
    for enr in stuck:
        step_no = int(enr.get("current_step") or 0) + 1
        rec = ((await aexec(sb.table("email_sequence_sends").select("status").eq("enrollment_id", enr["id"]).eq("step_number", step_no).limit(1))).data or [])
        if rec and rec[0].get("status") == "sent":
            following = ((await aexec(sb.table("email_sequence_steps").select("step_number,delay_days").eq("sequence_id", enr["sequence_id"]).eq("step_number", step_no + 1).limit(1))).data or [])
            update = {"current_step": step_no, "locked_at": None, "locked_by": None, "last_error": "recovered_after_worker_crash"}
            if following:
                update.update(status="active", next_send_at=_iso(_now() + timedelta(days=max(int(following[0].get("delay_days") or 0), MIN_FOLLOWUP_GAP_DAYS if enr.get("campaign_id") else 0))))
            else:
                update.update(status="completed", next_send_at=None)
            advanced += 1
        else:
            update = {"status": "active", "locked_at": None, "locked_by": None, "next_send_at": _iso(_now()), "last_error": "released_after_worker_crash"}
            released += 1
        (await aexec(sb.table("email_sequence_enrollments").update(update).eq("id", enr["id"]).eq("status", "sending")))
    return {"stuck": len(stuck), "released": released, "advanced": advanced}


async def process_due_sends(limit: int = 200) -> dict:
    """Process due sequence steps safely. A provider acceptance is the only
    event that advances the state machine. Failed sends remain retryable;
    permanent recipient problems stop the enrollment."""
    import asyncio as _asyncio
    from app.integrations.prod import send_policy
    from app.integrations.prod.email_outreach import send_to_lead

    limit = max(1, min(int(limit or 200), 1000))
    now = _iso(_now())
    due = ((await aexec(_sb().table("email_sequence_enrollments")
           .select("id,tenant_id,sequence_id,assignment_id,current_step,next_send_at,status,campaign_id,ai_copy_enabled")
           .eq("status", "active").lte("next_send_at", now).order("next_send_at").limit(limit))).data or [])

    sent = stopped = errors = deferred = 0
    winners: dict[tuple, Optional[str]] = {}
    defer_reasons: dict[str, int] = {}
    for enr in due:
        if not (await offload(_claim, enr["id"])):
            continue
        try:
            # Parent state is authoritative even if a due row was selected just
            # before a pause/complete transition. Never cross this gate to a
            # provider call unless the sequence is still active.
            parent = ((await aexec(_sb().table("email_sequences").select("status")
                       .eq("id", enr["sequence_id"]).eq("tenant_id", enr["tenant_id"])
                       .limit(1))).data or [])
            parent_status = str(parent[0].get("status") or "") if parent else "missing"
            if parent_status != "active":
                blocked_status = "paused" if parent_status == "paused" else "stopped_manual"
                (await aexec(_sb().table("email_sequence_enrollments").update({
                    "status": blocked_status, "next_send_at": None,
                    "deferred_reason": f"sequence_{parent_status}",
                    "locked_at": None, "locked_by": None,
                }).eq("id", enr["id"]).eq("status", "sending")))
                if blocked_status == "paused":
                    deferred += 1
                else:
                    stopped += 1
                continue
            campaign_policy = await _campaign_policy(enr.get("campaign_id"))
            # Billing safety: refunds/disputes explicitly suspend outbound sends.
            # Past-due subscriptions are allowed only inside the configured grace window.
            billing = ((await aexec(_sb().table("tenants").select("billing_status,billing_grace_until,billing_outbound_suspended").eq("id", enr["tenant_id"]).limit(1))).data or [])
            if billing:
                b = billing[0]
                if b.get("billing_outbound_suspended"):
                    (await offload(_defer, enr["id"], _iso(_now() + timedelta(hours=6)), "billing_outbound_suspended"))
                    deferred += 1
                    defer_reasons["billing_outbound_suspended"] = defer_reasons.get("billing_outbound_suspended", 0) + 1
                    continue
                if b.get("billing_status") in {"canceled", "unpaid", "incomplete", "incomplete_expired", "paused"}:
                    (await offload(_defer, enr["id"], _iso(_now() + timedelta(hours=6)), "billing_status_blocked"))
                    deferred += 1
                    defer_reasons["billing_status_blocked"] = defer_reasons.get("billing_status_blocked", 0) + 1
                    continue
                if b.get("billing_status") == "past_due":
                    try:
                        grace = datetime.fromisoformat(str(b.get("billing_grace_until")).replace("Z", "+00:00")) if b.get("billing_grace_until") else None
                    except ValueError:
                        grace = None
                    if not grace or grace <= datetime.now(timezone.utc):
                        (await offload(_defer, enr["id"], _iso(_now() + timedelta(hours=6)), "billing_grace_expired"))
                        deferred += 1
                        defer_reasons["billing_grace_expired"] = defer_reasons.get("billing_grace_expired", 0) + 1
                        continue

            if await _reply_requires_stop(
                enr["tenant_id"], enr["assignment_id"],
                bool(campaign_policy.get("stop_on_reply", True)),
            ):
                (await aexec(_sb().table("email_sequence_enrollments").update({"status": "stopped_reply", "locked_at": None, "locked_by": None}).eq("id", enr["id"]).eq("status", "sending")))
                stopped += 1
                continue

            steps = ((await aexec(_sb().table("email_sequence_steps").select("*").eq("sequence_id", enr["sequence_id"]).order("step_number"))).data or [])
            step_no = int(enr.get("current_step") or 0) + 1
            if step_no > 1 and not bool(campaign_policy.get("auto_followup", True)):
                (await aexec(_sb().table("email_sequence_enrollments").update({"status": "completed", "next_send_at": None, "locked_at": None, "locked_by": None, "deferred_reason": "campaign_followup_disabled"}).eq("id", enr["id"]).eq("status", "sending")))
                continue
            if enr.get("campaign_id") and not _inside_campaign_window(campaign_policy):
                (await offload(_defer, enr["id"], _iso(_now() + timedelta(minutes=30)), "campaign_send_window"))
                deferred += 1
                defer_reasons["campaign_send_window"] = defer_reasons.get("campaign_send_window", 0) + 1
                continue
            step = next((s for s in steps if int(s["step_number"]) == step_no), None)
            if not step or (enr.get("campaign_id") and step_no > MAX_CAMPAIGN_STEPS):
                (await aexec(_sb().table("email_sequence_enrollments").update({"status": "completed", "next_send_at": None, "locked_at": None, "locked_by": None}).eq("id", enr["id"]).eq("status", "sending")))
                continue
            lead = await _lead_for_assignment(enr["assignment_id"])
            if step.get("only_if") and lead and not step_applies(step["only_if"], lead):
                following = next((s for s in steps if int(s["step_number"]) == step_no + 1), None)
                had = (await aexec(_sb().table("email_sequence_sends").select("id").eq("enrollment_id", enr["id"]).limit(1))).data
                gap = int(following.get("delay_days") or 0) if following and had else 0
                (await aexec(_sb().table("email_sequence_enrollments").update({
                    "current_step": step_no, "status": "active" if following else "completed",
                    "next_send_at": _iso(_now() + timedelta(days=gap)) if following else None,
                    "locked_at": None, "locked_by": None,
                }).eq("id", enr["id"]).eq("status", "sending")))
                continue
            if step.get("subject_b"):
                key = (enr["sequence_id"], step_no)
                if key not in winners:
                    winners[key] = await offload(_winner, enr["tenant_id"], enr["sequence_id"], step)
                step = {**step, "subject": winners[key]} if winners[key] else _variant(step, enr["id"])
            if enr.get("campaign_id") and bool(campaign_policy.get("require_verified_email", True)):
                # One definition of "verified" (contact_state.email_level) over the evidence the pipeline actually stored.
                from app.integrations.prod.contact_state import email_level
                from app.integrations.prod.email_outreach import load_email_evidence
                verified = email_level(await load_email_evidence(lead)) is not None
                if not verified:
                    (await offload(_defer, enr["id"], _iso(_now() + timedelta(hours=6)), "campaign_verified_email_required"))
                    deferred += 1
                    defer_reasons["campaign_verified_email_required"] = defer_reasons.get("campaign_verified_email_required", 0) + 1
                    continue
            if enr.get("campaign_id") and campaign_policy.get("exclude_eu_uk", True):
                from app.integrations.prod.outreach_compliance import is_eu_uk
                if is_eu_uk(lead):
                    (await aexec(_sb().table("email_sequence_enrollments").update({"status": "stopped_manual", "next_send_at": None, "last_error": "eu_uk_excluded", "locked_at": None, "locked_by": None}).eq("id", enr["id"]).eq("status", "sending")))
                    stopped += 1
                    continue
            if enr.get("campaign_id") and enr.get("ai_copy_enabled"):
                # Approval mode (auto_send off) holds every draft until the operator approves it; on an auto-send campaign a draft is still
                # held when its claims failed validation. `approved` must be exactly True: a missing or null value is NOT approval
                # (it used to be read as "not False" and sent unreviewed).
                from app.integrations.prod.autonomous_copy import get_or_create_copy
                draft = await get_or_create_copy(enr["campaign_id"], enr["id"], enr["assignment_id"], step_no, step["subject"], step["body_html"], step.get("body_text") or "")
                if draft.get("approved") is not True:
                    (await offload(_defer, enr["id"], _iso(_now() + timedelta(hours=1)), "awaiting_approval"))
                    deferred += 1
                    defer_reasons["awaiting_approval"] = defer_reasons.get("awaiting_approval", 0) + 1
                    continue
            gate = send_policy.can_send_now(
                enr["tenant_id"], lead, assignment_id=enr["assignment_id"],
                from_email=_from_email(enr["tenant_id"]), respect_hours=True,
            )
            if not gate["ok"]:
                (await offload(_defer, enr["id"], gate["retry_after"], gate["reason"]))
                deferred += 1
                defer_reasons[gate["reason"]] = defer_reasons.get(gate["reason"], 0) + 1
                continue

            # send_to_lead performs the final opt-out, DNS/MX, policy and SES checks.
            # It also records the provider message ID in email_sends.
            send_id = (await offload(_record_step_start, enr, step_no, lead.get("email") or "", step["subject"]))
            if not send_id:
                # Existing durable record: if it was already sent, advance state;
                # if it is still sending, don't duplicate the provider call.
                existing = ((await aexec(_sb().table("email_sequence_sends").select("id,status,provider_id")
                            .eq("enrollment_id", enr["id"]).eq("step_number", step_no).limit(1))).data or [])
                if existing and existing[0].get("status") == "sent":
                    result = {"ok": True, "provider_id": existing[0].get("provider_id")}
                else:
                    (await offload(_release_failure, enr["id"], "step_already_in_flight", _iso(_now() + timedelta(minutes=10))))
                    deferred += 1
                    continue
            else:
                campaign_id = enr.get("campaign_id")
                budget_reserved = False
                if campaign_id:
                    try:
                        budget = (await aexec(_sb().rpc("reserve_campaign_email_slot", {"p_campaign_id": campaign_id, "p_requested": 1}))).data or {}
                        budget_reserved = bool(budget.get("ok") and int(budget.get("reserved") or 0) >= 1)
                    except Exception:
                        budget_reserved = False
                    if not budget_reserved:
                        (await aexec(_sb().table("email_sequence_sends").update({"status": "deferred", "error": "daily_campaign_email_limit_reached"}).eq("id", send_id)))
                        (await offload(_defer, enr["id"], _iso(_now() + timedelta(hours=2)), "daily_campaign_email_limit_reached"))
                        deferred += 1
                        continue
                subject = step["subject"]
                body_html = step["body_html"]
                body_text = step.get("body_text") or ""
                if campaign_id and enr.get("ai_copy_enabled"):
                    try:
                        from app.integrations.prod.autonomous_copy import get_or_create_copy
                        copy = await get_or_create_copy(campaign_id, enr["id"], enr["assignment_id"], step_no, subject, body_html, body_text)
                        subject, body_html, body_text = copy["subject"], copy["body_html"], copy.get("body_text") or ""
                    except Exception:
                        logger.warning("AI campaign copy failed; using sequence template", exc_info=True)
                thread_headers: dict = {}
                if step_no > 1 and os.getenv("SEQUENCE_THREAD_FOLLOWUPS", "1") != "0":
                    try:
                        thread_subject, thread_headers = await _thread_of_first_email(enr["id"], enr["tenant_id"])
                        subject = thread_subject or subject
                    except Exception:
                        logger.warning("follow-up threading lookup failed; sending as a new thread", exc_info=True)
                await _asyncio.sleep(send_policy.jitter_seconds())
                result = await send_to_lead(
                    enr["tenant_id"], enr["assignment_id"], subject,
                    body_html, body_text, enforce_policy=True, campaign_id=campaign_id,
                    provider_operation_id=f"leadx:sequence:{send_id}",
                    extra_headers=thread_headers or None,
                    require_verified_email=bool(campaign_policy.get("require_verified_email", True)) if campaign_id else True,
                    exclude_eu_uk=bool(campaign_policy.get("exclude_eu_uk", True)) if campaign_id else True,
                )
                (await offload(_finish_step, send_id, result))
                if result.get("uncertain"):  # may be delivered: move on, because a missed email is better than the same email twice
                    result = {**result, "ok": True}
                if campaign_id:
                    try:
                        if result.get("ok"):
                            (await aexec(_sb().rpc("consume_campaign_email_slot", {"p_campaign_id": campaign_id, "p_count": 1})))
                        elif budget_reserved:
                            (await aexec(_sb().rpc("release_campaign_email_slot", {"p_campaign_id": campaign_id, "p_count": 1})))
                    except Exception:
                        logger.warning("campaign budget reconciliation failed", exc_info=True)

            if result.get("deferred"):
                (await offload(_defer, enr["id"], result.get("retry_after") or now, result.get("error") or "deferred"))
                deferred += 1
                continue
            if not result.get("ok"):
                err = result.get("error") or "send_failed"
                if err == "sender_profile_incomplete":
                    (await offload(_defer, enr["id"], _iso(_now() + timedelta(hours=6)), err))
                    deferred += 1
                    defer_reasons[err] = defer_reasons.get(err, 0) + 1
                    continue
                if err in {"no_email_on_lead", "recipient_opted_out", "email_undeliverable"}:
                    (await aexec(_sb().table("email_sequence_enrollments").update({"status": "stopped_optout", "last_error": err, "locked_at": None, "locked_by": None}).eq("id", enr["id"]).eq("status", "sending")))
                    stopped += 1
                else:
                    # Provider/network failures are retryable; exponential retry is
                    # handled at this state-machine level, not by advancing the step.
                    retry = _now() + timedelta(minutes=15)
                    (await offload(_release_failure, enr["id"], err, _iso(retry)))
                    errors += 1
                continue

            following = next((s for s in steps if int(s["step_number"]) == step_no + 1), None)
            update = {
                "current_step": step_no, "updated_at": _iso(_now()),
                "deferred_reason": None, "last_error": None,
                "locked_at": None, "locked_by": None,
                "last_provider_id": result.get("provider_id") or result.get("id"),
            }
            if following and not (enr.get("campaign_id") and step_no >= MAX_CAMPAIGN_STEPS):
                update["status"] = "active"
                gap = int(following.get("delay_days") or 0)
                if enr.get("campaign_id"):
                    gap = max(gap, MIN_FOLLOWUP_GAP_DAYS)
                update["next_send_at"] = _iso(_now() + timedelta(days=gap))
            else:
                update["status"] = "completed"
                update["next_send_at"] = None
            (await aexec(_sb().table("email_sequence_enrollments").update(update).eq("id", enr["id"]).eq("status", "sending")))
            sent += 1
        except Exception as exc:
            logger.exception("process_due_sends failed for enrollment %s", enr.get("id"))
            try:
                (await offload(_release_failure, enr["id"], f"{type(exc).__name__}: {exc}", _iso(_now() + timedelta(minutes=15))))
            except Exception:
                logger.exception("sequence failure release failed")
            errors += 1

    return {"processed": len(due), "sent": sent, "stopped": stopped, "deferred": deferred, "defer_reasons": defer_reasons, "errors": errors}


def _from_email(tenant_id: str) -> str:
    if tenant_id in _FROM_CACHE:
        return _FROM_CACHE[tenant_id]
    from app.integrations.prod.email_outreach import tenant_from_email
    _FROM_CACHE[tenant_id] = tenant_from_email(tenant_id)
    return _FROM_CACHE[tenant_id]


@to_async
def transition_sequence(tenant_id: str, sequence_id: str, target: str, actor: str | None = None) -> dict:
    """Persist a sequence transition before changing eligible due work."""
    target = str(target or "").strip().lower()
    if target not in {"active", "paused", "completed"}:
        return {"ok": False, "error": "invalid_sequence_status"}
    sb = _sb()
    rows = (sb.table("email_sequences").select("*").eq("id", str(sequence_id))
            .eq("tenant_id", str(tenant_id)).limit(1).execute().data or [])
    if not rows:
        return {"ok": False, "error": "sequence_not_found"}
    current = str(rows[0].get("status") or "")
    if current == target:
        return {"ok": True, "sequence": rows[0], "idempotent": True}
    allowed = {"active": {"paused", "completed"}, "paused": {"active", "completed"}}
    if target not in allowed.get(current, set()):
        return {"ok": False, "error": f"invalid_transition:{current}:{target}"}
    now = _iso(_now())
    updated = (sb.table("email_sequences").update({
        "status": target, "transitioned_at": now, "updated_at": now,
        "last_transition_error": None,
    }).eq("id", str(sequence_id)).eq("tenant_id", str(tenant_id)).eq("status", current)
               .execute().data or [])
    if not updated:
        return {"ok": False, "error": "transition_conflict"}
    if target == "paused":
        # Paused enrollments retain their row but have no due timestamp, so a
        # recurring tick cannot create/send work while the parent is paused.
        sb.table("email_sequence_enrollments").update({
            "status": "paused", "next_send_at": None, "paused_at": now,
            "deferred_reason": "sequence_paused", "locked_at": None, "locked_by": None,
        }).eq("tenant_id", str(tenant_id)).eq("sequence_id", str(sequence_id)).in_("status", ["active", "sending"]).execute()
    elif target == "active":
        sb.table("email_sequence_enrollments").update({
            "status": "active", "next_send_at": now, "paused_at": None,
            "deferred_reason": None, "locked_at": None, "locked_by": None,
        }).eq("tenant_id", str(tenant_id)).eq("sequence_id", str(sequence_id)).eq("status", "paused").execute()
    else:
        sb.table("email_sequence_enrollments").update({
            "status": "stopped_manual", "next_send_at": None, "paused_at": None,
            "deferred_reason": "sequence_completed", "locked_at": None, "locked_by": None,
        }).eq("tenant_id", str(tenant_id)).eq("sequence_id", str(sequence_id)).in_("status", ["active", "sending", "paused"]).execute()
    return {"ok": True, "sequence": updated[0], "next_run_at": now if target == "active" else None,
            "retry_at": None, "terminal_reason": "sequence_completed" if target == "completed" else None}
