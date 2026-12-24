"""Acelune 9.0 event-driven automation engine.

Durable events are queued in Postgres and processed asynchronously by workers.
Workflow graphs are intentionally bounded: conditions + explicit actions only;
no arbitrary code execution and no unbounded recursion.
"""
from __future__ import annotations
import logging, os, socket
import time
from datetime import datetime, timezone, timedelta
from typing import Any
from app.services.aio import aexec, offload
from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.automation")
WORKER = f"automation:{socket.gethostname()}:{os.getpid()}"
STUCK_AFTER = timedelta(minutes=15)
MAX_ATTEMPTS = 5
ALLOWED_ACTIONS = {"send_email","enroll_sequence","stop_sequence","create_task","notify_owner","create_deal","advance_deal_stage","close_deal","update_lead","escalate_owner","score_reply","wait"}

def _sb(): return get_supabase()

def enqueue_event(tenant_id: str, event_type: str, subject_type: str, subject_id: str|None, payload: dict, key: str) -> str|None:
    """Persist the source event; callers must observe a queue failure."""
    try:
        r = _sb().rpc("enqueue_automation_event", {"p_tenant_id":tenant_id,"p_event_type":event_type,"p_subject_type":subject_type,"p_subject_id":subject_id,"p_payload":payload or {},"p_idempotency_key":key}).execute()
        return str(r.data) if r.data else None
    except Exception as exc:
        # Silent drops violate the durable scheduling contract. Webhook callers
        # may catch this and persist their own terminal response, but the event
        # producer must not claim successful enqueue.
        logger.error("automation event enqueue failed tenant=%s key=%s", tenant_id, key, exc_info=True)
        raise RuntimeError("automation event queue unavailable") from exc

def try_enqueue(*args) -> None:
    """For screens where the person's change is already saved: a queue fault is logged, not shown as a failed save."""
    try:
        enqueue_event(*args)
    except Exception:
        logger.debug("event not queued")  # enqueue_event has logged the cause


def _match(trigger: dict, event: dict) -> bool:
    if trigger.get("event") and trigger.get("event") != event.get("event_type"): return False
    conditions = trigger.get("conditions") or []
    payload = event.get("payload") or {}
    for c in conditions:
        field, op, expected = c.get("field"), c.get("op","eq"), c.get("value")
        actual = payload.get(field)
        if op == "eq" and actual != expected: return False
        if op == "neq" and actual == expected: return False
        if op == "gte" and float(actual or 0) < float(expected): return False
        if op == "lte" and float(actual or 0) > float(expected): return False
        if op == "contains" and str(expected).lower() not in str(actual or "").lower(): return False
    return True

async def _action(tenant_id: str, action: dict, event: dict) -> dict:
    kind = action.get("type")
    if kind not in ALLOWED_ACTIONS: return {"ok":False,"error":"unsupported_action"}
    ev_payload = event.get("payload") or {}
    p = {**ev_payload, **(action.get("params") or {})}
    for _k in ("title", "message", "description"):  # "Follow up: {title}" -> filled from the event payload; unknown {names} are left as written
        _v = (action.get("params") or {}).get(_k)
        if isinstance(_v, str) and "{" in _v:
            class _Safe(dict):
                def __missing__(self, key):
                    return "{" + key + "}"
            try:
                p[_k] = _v.format_map(_Safe({k: v for k, v in ev_payload.items() if isinstance(v, (str, int, float))}))
            except Exception:
                p[_k] = _v
    sb = _sb()
    if kind == "score_reply": return {"ok":True,"score":p.get("reply_score",0)}
    if kind == "notify_owner":
        from app.integrations.prod.unsubscribe import notify_tenant
        await notify_tenant(tenant_id, str(p.get("message") or "Acelune automation notification"))
        return {"ok":True}
    if kind == "create_task":
        row = {"tenant_id":tenant_id,"title":str(p.get("title") or "Follow up with lead"),"description":str(p.get("description") or "Created by Acelune automation"),"priority":str(p.get("priority") or "high"),"status":"open","assigned_to":p.get("owner")}
        if p.get("deal_id"): row["deal_id"]=p["deal_id"]
        if p.get("assignment_id"):
            linked=(await aexec(sb.table("lead_assignments").select("crm_company_id,crm_contact_id,assigned_to").eq("id",p["assignment_id"]).eq("tenant_id",tenant_id).limit(1))).data or []
            if linked:
                row["company_id"], row["contact_id"] = linked[0].get("crm_company_id"), linked[0].get("crm_contact_id")
                row["assigned_to"] = row["assigned_to"] or linked[0].get("assigned_to")
        link = next((k for k in ("deal_id", "contact_id", "company_id") if row.get(k)), None)
        if link:
            same = (await aexec(sb.table("tasks").select("id,status,created_at").eq("tenant_id", tenant_id).eq(link, row[link]).eq("title", row["title"]).order("created_at", desc=True).limit(1))).data or []
            # Open, or made after this event arrived: the same task on a retry, even if someone already finished it.
            if same and (same[0].get("status") == "open" or str(same[0].get("created_at") or "") >= str(event.get("created_at") or "~")):
                return {"ok": True, "task_id": same[0]["id"], "existing": True}
        out=(await aexec(sb.table("tasks").insert(row))).data or []
        return {"ok":True,"task_id":out[0].get("id") if out else None}
    if kind == "create_deal":
        aid=p.get("assignment_id")
        if not aid: return {"ok":False,"error":"assignment_required"}
        existing=(await aexec(sb.table("deals").select("id").eq("tenant_id",tenant_id).eq("source_assignment_id",aid).limit(1))).data or []
        if existing: return {"ok":True,"deal_id":existing[0]["id"],"existing":True}
        a=(await aexec(sb.table("lead_assignments").select("lead_id,assigned_to,value_estimate,crm_company_id,crm_contact_id").eq("id",aid).eq("tenant_id",tenant_id).limit(1))).data or []
        if not a: return {"ok":False,"error":"assignment_not_found"}
        lead=(await aexec(sb.table("leads_global").select("name").eq("id",a[0]["lead_id"]).limit(1))).data or []
        title=f"{(lead[0].get('name') if lead else 'New lead')} opportunity"
        stages=(await aexec(sb.table("deal_stages").select("id").eq("tenant_id",tenant_id).eq("is_won",False).eq("is_lost",False).order("position").limit(1))).data or []
        row={"tenant_id":tenant_id,"title":title[:200],"status":"open","source":"leadx_automation","source_assignment_id":aid,"owner":a[0].get("assigned_to"),"value":a[0].get("value_estimate"),"company_id":a[0].get("crm_company_id"),"primary_contact_id":a[0].get("crm_contact_id")}
        if stages: row["stage_id"]=stages[0]["id"]
        try:
            out=(await aexec(sb.table("deals").insert(row))).data or []
        except Exception:  # uq_deals_automation_assignment: another worker created it first
            out=(await aexec(sb.table("deals").select("id").eq("tenant_id",tenant_id).eq("source_assignment_id",aid).limit(1))).data or []
            if not out: raise
        return {"ok":True,"deal_id":out[0].get("id") if out else None}
    if kind in {"advance_deal_stage", "close_deal"}:
        deal_id = p.get("deal_id")
        if not deal_id and p.get("assignment_id"):
            created = await _action(tenant_id, {"type": "create_deal", "params": p}, event)
            deal_id = created.get("deal_id")
        if not deal_id:
            return {"ok": False, "error": "deal_or_assignment_required"}
        stage_query = sb.table("deal_stages").select("id,slug,name,position,probability,is_won,is_lost").eq("tenant_id", tenant_id)
        if kind == "close_deal":
            outcome = str(p.get("outcome") or "won").lower()
            stage_query = stage_query.eq("is_won", outcome == "won").eq("is_lost", outcome == "lost")
        elif p.get("stage_slug"):
            stage_query = stage_query.eq("slug", str(p["stage_slug"]))
        stages = (await aexec(stage_query.order("position").limit(1))).data or []
        if not stages:
            return {"ok": False, "error": "deal_stage_not_found"}
        stage = stages[0]
        if p.get("forward_only"):
            deal = ((await aexec(sb.table("deals").select("status,stage_id").eq("id", deal_id).eq("tenant_id", tenant_id).limit(1))).data or [{}])[0]
            now_at = ((await aexec(sb.table("deal_stages").select("position").eq("id", deal["stage_id"]).limit(1))).data or [{}])[0] if deal.get("stage_id") else {}
            if deal.get("status") != "open" or int(now_at.get("position") or 0) >= int(stage.get("position") or 0):
                return {"ok": True, "deal_id": deal_id, "unchanged": True}
        patch = {"stage_id": stage["id"], "probability": stage.get("probability"), "updated_at": datetime.now(timezone.utc).isoformat()}
        if kind == "close_deal":
            patch.update({"status": "won" if stage.get("is_won") else "lost", "actual_close_date": datetime.now(timezone.utc).date().isoformat()})
        updated = (await aexec(sb.table("deals").update(patch).eq("id", deal_id).eq("tenant_id", tenant_id))).data or []
        return {"ok": bool(updated), "deal_id": deal_id, "stage_id": stage["id"], "status": patch.get("status", "open")}
    if kind == "escalate_owner":
        deal = await _action(tenant_id,{"type":"create_deal","params":p},event)
        task = await _action(tenant_id,{"type":"create_task","params":{**p,"deal_id":deal.get("deal_id"),"priority":"urgent","title":p.get("title") or "Hot reply — owner action required"}},event)
        return {"ok":True,"deal":deal,"task":task}
    if kind == "enroll_sequence":
        from app.integrations.prod.sequences import enroll_leads
        return await enroll_leads(tenant_id,str(p.get("sequence_id")),[str(p["assignment_id"])],ai_copy_enabled=bool(p.get("ai_copy_enabled",False)))
    if kind == "stop_sequence":
        q=sb.table("email_sequence_enrollments").update({"status":"stopped_automation","locked_at":None,"locked_by":None}).eq("tenant_id",tenant_id).eq("assignment_id",p.get("assignment_id")).in_("status",["active","sending"])
        return {"ok":bool((await aexec(q)).data is not None)}
    if kind == "update_lead":
        allowed={"lead_state","priority_score","lead_value_score","risk_score","gate_decision"}
        patch={k:v for k,v in (action.get("params") or {}).items() if k in allowed}
        if not patch or not p.get("lead_id"): return {"ok":False,"error":"safe_lead_patch_required"}
        # leads_global is shared by every tenant, so a tenant's rule writes to its own assignment only.
        owned = (await aexec(
            sb.table("lead_assignments").select("id,custom_fields").eq("tenant_id",tenant_id).eq("lead_id",p["lead_id"]).limit(1)
        )).data or []
        if not owned:
            return {"ok":False,"error":"lead_not_assigned_to_tenant"}
        out=(await aexec(sb.table("lead_assignments").update({"custom_fields":{**(owned[0].get("custom_fields") or {}),**patch}}).eq("id",owned[0]["id"]).eq("tenant_id",tenant_id))).data or []
        return {"ok":bool(out),"error":None if out else "lead_not_found"}
    if kind == "send_email":
        from app.integrations.prod.email_outreach import send_to_lead
        if not p.get("assignment_id"): return {"ok":False,"error":"assignment_required"}
        active = (await aexec(sb.table("email_sequence_enrollments").select("id").eq("tenant_id", tenant_id).eq("assignment_id", p["assignment_id"]).in_("status", ["active", "sending"]).limit(1))).data or []
        if active:
            return {"ok":False,"error":"assignment_owned_by_sequence"}
        return await send_to_lead(tenant_id,p["assignment_id"],str(p.get("subject") or ""),str(p.get("body_html") or ""),str(p.get("body_text") or ""),reply_to=p.get("reply_to"),provider_operation_id=f"leadx:automation:{event.get('id') or p.get('event_id') or p.get('assignment_id')}")
    return {"ok":False,"error":"unhandled_action"}

def _is_positive_reply(event: dict) -> bool:
    payload = event.get("payload") or {}
    return bool(event.get("event_type") == "email.reply_received" and payload.get("assignment_id")
                and payload.get("category") != "opt_out"
                and (payload.get("category") == "positive" or int(payload.get("reply_score") or 0) >= 70))


async def _positive_reply_deal(event: dict) -> None:
    """A positive reply always becomes one deal and one task. Runs before tenant workflows, so a broken rule cannot block it."""
    tenant_id, payload = event["tenant_id"], event.get("payload") or {}
    deal = await _action(tenant_id, {"type": "create_deal", "params": payload}, event)
    if not deal.get("ok") or not deal.get("deal_id"):
        raise RuntimeError(deal.get("error") or "deal_not_created")
    params = {**payload, "deal_id": deal["deal_id"]}
    await _action(tenant_id, {"type": "advance_deal_stage", "params": {**params, "stage_slug": "qualified", "forward_only": True}}, event)
    await _action(tenant_id, {"type": "create_task", "params": {**params, "priority": "high", "title": "Follow up on positive reply"}}, event)


def _wait_for(action: dict) -> timedelta:
    """Length of a wait step: one hour to 90 days, three days when unset."""
    params = action.get("params") or {}
    try:
        hours = float(params.get("hours") or 0) + 24 * float(params.get("days") or 0)
    except (TypeError, ValueError):
        hours = 0
    return timedelta(hours=max(1.0, min(hours or 72.0, 2160.0)))


async def _has_replied(event: dict) -> bool:
    """A person (not an auto-reply) answered for this lead after the event that started the run."""
    assignment = (event.get("payload") or {}).get("assignment_id")
    if not assignment:
        return False
    rows = (await aexec(_sb().table("email_replies").select("category,created_at").eq("tenant_id", event["tenant_id"])
            .eq("assignment_id", assignment).gt("created_at", event.get("created_at")).limit(20))).data or []
    return any(r.get("category") != "auto_reply" for r in rows)


async def _wait_until(wf: dict, run_id: str | None) -> tuple[datetime, str] | None:
    """When this run must wait for capacity or cooldown, the time to try again and the reason."""
    now = datetime.now(timezone.utc)
    q = _sb().table("workflow_runs").select("id").eq("workflow_id", wf["id"]).in_("status", ["running", "processing"])
    if run_id: q = q.neq("id", run_id)
    if len((await aexec(q.limit(101))).data or []) >= max(1, min(int(wf.get("max_concurrency") or 10), 100)):
        return now + timedelta(minutes=1), "waiting_for_capacity"
    cooldown = max(0, int(wf.get("cooldown_seconds") or 0))
    if cooldown:
        last = (await aexec(_sb().table("workflow_runs").select("completed_at").eq("workflow_id", wf["id"]).eq("status", "completed")
                .gte("completed_at", (now - timedelta(seconds=cooldown)).isoformat()).order("completed_at", desc=True).limit(1))).data or []
        if last:
            done = datetime.fromisoformat(str(last[0]["completed_at"]).replace("Z", "+00:00"))
            return done + timedelta(seconds=cooldown), "cooldown"
    return None


async def release_stuck_events() -> int:
    """Return events whose worker died to the queue; finished actions are skipped when they resume."""
    now = datetime.now(timezone.utc)
    rows = (await aexec(_sb().table("automation_events").select("id,attempts").eq("status", "processing")
            .lte("locked_at", (now - STUCK_AFTER).isoformat()).limit(200))).data or []
    for row in rows:
        await aexec(_sb().table("automation_events").update({
            "status": "failed" if int(row.get("attempts") or 0) >= MAX_ATTEMPTS else "queued", "error": "worker_lost",
            "available_at": now.isoformat(), "locked_at": None, "locked_by": None,
        }).eq("id", row["id"]).eq("status", "processing"))
    return len(rows)


async def process_events(limit: int = 100, event_id: str | None = None) -> dict:
    """Process queued events, or only ``event_id`` when a durable job owns that event."""
    limit=max(1,min(int(limit or 100),500))
    q=_sb().table("automation_events").select("*").eq("status","queued").lte("available_at",datetime.now(timezone.utc).isoformat())
    if event_id: q=q.eq("id",event_id)
    rows=(await aexec(q.order("created_at").limit(limit))).data or []
    processed=0; matched=0; failed=0
    for event in rows:
        execution_id = ""
        run_id = None
        attempts = int(event.get("attempts") or 0) + 1
        claimed=(await aexec(_sb().table("automation_events").update({"status":"processing","locked_at":datetime.now(timezone.utc).isoformat(),"locked_by":WORKER,"attempts":attempts}).eq("id",event["id"]).eq("status","queued"))).data or []
        if not claimed: continue
        retry_later: datetime | None = None
        try:
            if _is_positive_reply(event):
                await _positive_reply_deal(event)
                matched+=1
            workflows=(await aexec(_sb().table("workflow_definitions").select("*").eq("tenant_id",event["tenant_id"]).eq("enabled",True).eq("trigger_type",event["event_type"]).limit(100))).data or []
            for wf in workflows:
                graph=wf.get("graph") or {}
                trigger=graph.get("trigger") or {"event":event["event_type"],"conditions":graph.get("conditions") or []}
                if not _match(trigger,event): continue
                matched+=1
                execution = await ensure_execution(event, wf)
                if not execution.get("run", True):
                    continue
                execution_id = str(execution.get("execution_id") or "")
                idem=f"{wf['id']}:{event['id']}"
                # Idempotency is enforced before executing actions. An upsert alone
                # can return an already-completed row and accidentally replay every
                # action on a retry/reconnect.
                existing=(await aexec(_sb().table("workflow_runs").select("id,status,current_node").eq("workflow_id",wf["id"]).eq("idempotency_key",idem).limit(1))).data or []
                if existing and existing[0].get("status") == "completed":
                    continue
                # This worker holds the event claim, so a run still marked running belongs to a worker that died: resume it.
                wait = await _wait_until(wf, existing[0]["id"] if existing else None)
                if wait:
                    retry_later = min(retry_later or wait[0], wait[0])
                    if existing: await aexec(_sb().table("workflow_runs").update({"status":"queued"}).eq("id",existing[0]["id"]))
                    else: await aexec(_sb().table("workflow_runs").insert({"workflow_id":wf["id"],"tenant_id":event["tenant_id"],"event_id":event["id"],"idempotency_key":idem,"status":"queued","context":event.get("payload") or {},"current_node":wait[1]}))
                    continue
                node = str(existing[0].get("current_node") or "") if existing else ""
                node, _, not_before = node.partition("@")  # "action:2@<time>": paused at a wait step
                done_actions = int(node[7:]) if node.startswith("action:") else 0
                if not_before and datetime.fromisoformat(not_before) > datetime.now(timezone.utc):
                    resume = datetime.fromisoformat(not_before)  # another workflow woke this event early
                    retry_later = min(retry_later or resume, resume)
                    continue
                if existing:
                    run_id=existing[0]["id"]
                    await aexec(_sb().table("workflow_runs").update({"status":"running","event_id":event["id"],"context":event.get("payload") or {},"error":None}).eq("id",run_id))
                else:
                    run=(await aexec(_sb().table("workflow_runs").insert({"workflow_id":wf["id"],"tenant_id":event["tenant_id"],"event_id":event["id"],"idempotency_key":idem,"status":"running","context":event.get("payload") or {},"current_node":"start"}))).data or []
                    if not run: continue
                    run_id=run[0]["id"]
                paused = False
                for index, action in enumerate((graph.get("actions") or [])[:25]):
                    if index < done_actions: continue  # finished before a retry
                    if action.get("type") == "wait":
                        resume = datetime.now(timezone.utc) + _wait_for(action)
                        await aexec(_sb().table("workflow_runs").update({"status":"queued","current_node":f"action:{index+1}@{resume.isoformat()}"}).eq("id",run_id))
                        retry_later = min(retry_later or resume, resume)
                        paused = True
                        break
                    if not (action.get("unless_replied") and await _has_replied(event)):
                        res=await _action(event["tenant_id"],action,event)
                        if not res.get("ok") and action.get("required",True): raise RuntimeError(res.get("error") or "automation_action_failed")
                    await aexec(_sb().table("workflow_runs").update({"current_node":f"action:{index+1}"}).eq("id",run_id))
                if paused:
                    continue
                await aexec(_sb().table("workflow_runs").update({"status":"completed","current_node":"done","completed_at":datetime.now(timezone.utc).isoformat()}).eq("id",run_id))
                if execution_id:
                    await update_execution(execution_id, status="completed")
            if retry_later:  # waiting is not a failed attempt
                await aexec(_sb().table("automation_events").update({"status":"queued","attempts":attempts-1,"available_at":retry_later.isoformat(),"locked_at":None,"locked_by":None}).eq("id",event["id"]))
                continue
            await aexec(_sb().table("automation_events").update({"status":"done","processed_at":datetime.now(timezone.utc).isoformat(),"locked_at":None,"locked_by":None}).eq("id",event["id"]))
            processed+=1
        except Exception as exc:
            failed+=1
            status="failed" if attempts>=MAX_ATTEMPTS else "queued"
            await aexec(_sb().table("automation_events").update({"status":status,"error":str(exc)[:1000],"available_at":(datetime.now(timezone.utc)+timedelta(minutes=min(60,2**attempts))).isoformat(),"locked_at":None,"locked_by":None}).eq("id",event["id"]))
            if run_id:  # a failed run must not count as running
                await aexec(_sb().table("workflow_runs").update({"status":status,"error":str(exc)[:1000]}).eq("id",run_id).eq("status","running"))
            if execution_id:
                retry_at = (datetime.now(timezone.utc) + timedelta(minutes=min(60, 2 ** attempts))).isoformat()
                await update_execution(
                    execution_id, status="failed" if attempts >= 5 else "retryable",
                    error=str(exc)[:1000], retry_at=None if attempts >= 5 else retry_at,
                    terminal_reason=str(exc)[:1000] if attempts >= 5 else None,
                )
    return {"ok":True,"processed":processed,"matched":matched,"failed":failed,"scanned":len(rows)}


from uuid import uuid5, NAMESPACE_URL


def execution_identity(tenant_id: str, source_event_id: str, workflow_id: str) -> str:
    """Stable execution identity across duplicate ticks and worker retries."""
    return str(uuid5(NAMESPACE_URL, f"leadx:automation:{tenant_id}:{source_event_id}:{workflow_id}"))


async def ensure_execution(event: dict, workflow: dict) -> dict:
    """Create one durable execution row for a tenant/event/workflow tuple."""
    tenant_id = str(event.get("tenant_id") or "")
    source_event_id = str(event.get("id") or "")
    workflow_id = str(workflow.get("id") or "")
    execution_id = execution_identity(tenant_id, source_event_id, workflow_id)
    sb = _sb()
    try:
        existing = (await aexec(sb.table("automation_executions").select("*")
                    .eq("tenant_id", tenant_id).eq("source_event_id", source_event_id)
                    .eq("workflow_id", workflow_id).limit(1))).data or []
        if existing:
            row = existing[0]
            if row.get("status") == "completed":
                return {"ok": True, "execution_id": str(row.get("execution_id") or execution_id), "run": False, "row": row}
            return {"ok": True, "execution_id": str(row.get("execution_id") or execution_id), "run": True, "row": row}
        inserted = (await aexec(sb.table("automation_executions").insert({
            "execution_id": execution_id, "tenant_id": tenant_id,
            "source_event_id": source_event_id, "workflow_id": workflow_id,
            "due_at": event.get("available_at") or event.get("created_at") or datetime.now(timezone.utc).isoformat(),
            "rule_version": int(workflow.get("version") or 1),
            "action_version": int(workflow.get("version") or 1), "status": "queued",
            "attempts": 0, "retry_at": None, "terminal_reason": None,
        }))).data or []
        if inserted:
            return {"ok": True, "execution_id": execution_id, "run": True, "row": inserted[0]}
        # A concurrent unique insert is a replay boundary, not a new action.
        return {"ok": True, "execution_id": execution_id, "run": False}
    except Exception as exc:
        # Pre-Task-4 schemas still retain workflow_runs idempotency. Return the
        # stable identity so callers can preserve that compatibility boundary.
        logger.warning("automation execution persistence unavailable: %s", exc)
        return {"ok": False, "execution_id": execution_id, "run": True, "retryable": True,
                "error": type(exc).__name__}


async def update_execution(execution_id: str, *, status: str, error: str | None = None,
                           retry_at: str | None = None, terminal_reason: str | None = None) -> None:
    try:
        payload = {"status": status, "updated_at": datetime.now(timezone.utc).isoformat(),
                   "retry_at": retry_at, "terminal_reason": terminal_reason or error}
        await aexec(_sb().table("automation_executions").update(payload).eq("execution_id", execution_id))
    except Exception:
        logger.warning("automation execution outcome persistence failed id=%s", execution_id, exc_info=True)


async def dispatch_due_events(limit: int = 100, seconds: float = 50) -> dict:
    """Turn due source events into one durable job handoff per event; ``limit`` is the page size."""
    limit = max(1, min(int(limit or 100), 500))
    await release_stuck_events()
    now = datetime.now(timezone.utc).isoformat()
    from app.integrations.prod import jobs
    dispatched = failed = scanned = 0
    stop_at = time.monotonic() + seconds
    while time.monotonic() < stop_at:
        # Handed-off events stay "queued" until their job runs, so page past them; the others leave the set.
        rows = (await aexec(_sb().table("automation_events").select("*").eq("status", "queued")
                .lte("available_at", now).order("created_at").order("id")
                .range(dispatched, dispatched + limit - 1))).data or []
        if not rows:
            break
        scanned += len(rows)
        done, bad = await _dispatch(rows, now, jobs)
        dispatched += done
        failed += bad
        if len(rows) < limit:
            break
    return {"ok": failed == 0, "dispatched": dispatched, "failed": failed, "scanned": scanned}


async def _dispatch(rows: list[dict], now: str, jobs) -> tuple[int, int]:
    dispatched = failed = 0
    for event in rows:
        workflows = (await aexec(_sb().table("workflow_definitions").select("*")
                      .eq("tenant_id", event["tenant_id"]).eq("enabled", True)
                      .eq("trigger_type", event["event_type"]).limit(100))).data or []
        executions = []
        for workflow in workflows:
            graph = workflow.get("graph") or {}
            trigger = graph.get("trigger") or {"event": event["event_type"], "conditions": graph.get("conditions") or []}
            if not _match(trigger, event):
                continue
            execution = await ensure_execution(event, workflow)
            if execution.get("run", True):
                executions.append(execution)
        if not executions and not _is_positive_reply(event):
            await aexec(_sb().table("automation_events").update({
                "status": "done", "processed_at": now,
            }).eq("id", event["id"]).eq("status", "queued"))
            continue
        # available_at changes on every retry, so a retry gets a new job instead of replaying the finished one.
        key = f"automation-event:{event['tenant_id']}:{event['id']}:{event.get('available_at')}"
        payload = {"tenant_id": event["tenant_id"], "source_event_id": str(event["id"]),
                   "source_event_key": key}
        try:
            handoff = await offload(
                jobs.submit, "automations.execute", payload,
                tenant_id=str(event["tenant_id"]), idempotency_key=key,
                operation_kind="automations.execute", actor_scope="worker",
                created_by="automation-scheduler", provider_required=True,
                max_attempts=5,
            )
            job_id = jobs.accepted_job_id(handoff)
            for execution in executions:
                await aexec(_sb().table("automation_executions").update({
                    "job_id": job_id, "updated_at": now,
                }).eq("execution_id", execution["execution_id"]))
            dispatched += 1
        except Exception as exc:
            failed += 1
            retry_at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
            for execution in executions:
                await update_execution(execution["execution_id"], status="retryable",
                                       error=str(exc)[:1000], retry_at=retry_at)
            await aexec(_sb().table("automation_events").update({
                "error": f"dispatch:{str(exc)[:900]}", "available_at": retry_at,
            }).eq("id", event["id"]))
    return dispatched, failed
