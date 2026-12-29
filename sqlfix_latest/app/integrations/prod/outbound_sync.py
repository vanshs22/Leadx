from __future__ import annotations
from app.services.aio import aexec, offload
import hashlib,hmac,json,logging,time
import httpx
from app.memory.supabase_client import get_supabase
from app.integrations.prod.net_safety import assert_public_url

logger=logging.getLogger("lead_engine.outbound_sync")

def _sb(): return get_supabase()

def _delivery_lookup(tenant_id, assignment_id, provider):
    try:
        rows=_sb().table("integration_deliveries").select("id,status").eq("tenant_id",tenant_id).eq("assignment_id",assignment_id).eq("provider",provider).eq("status","delivered").limit(1).execute().data or []
        return rows[0] if rows else None
    except Exception:
        return None

def _delivery(row):
    try:
        return (_sb().table("integration_deliveries").insert(row).execute().data or [row])[0]
    except Exception as exc:
        logger.warning("integration delivery log failed: %s",exc)
        return row

def _update_delivery(delivery_id, patch):
    try: _sb().table("integration_deliveries").update(patch).eq("id",delivery_id).execute()
    except Exception as exc: logger.warning("integration delivery update failed: %s",exc)

def _link_after_push(tenant_id, assignment_id, lead_id, provider, account_id, response):
    """Return path for two-way sync: remember which external record this assignment became."""
    try:
        body=response.json() if response.content else {}
        ext=(body.get("id") if provider=="hubspot" else (body.get("contact") or {}).get("id") or body.get("id"))
        if not (ext and account_id): return
        from app.integrations.prod.crm_sync import link_external
        link_external(_sb(),tenant_id,provider,str(account_id),str(ext),assignment_id,lead_id)
    except Exception as exc:
        logger.warning("sync link after push failed: %s",exc)

PUSH_PROVIDERS = ("salesforce", "hubspot", "pipedrive", "close", "gohighlevel", "webhook", "generic_http", "zapier", "make", "n8n",
                  "google_sheets")


def connected_push_providers(tenant_id: str) -> list[str]:
    rows = (_sb().table("integration_connections").select("provider").eq("tenant_id", tenant_id).eq("status", "connected")
            .in_("provider", list(PUSH_PROVIDERS)).execute().data or [])
    return sorted({r["provider"] for r in rows})


def enqueue_push(tenant_id: str, assignment_id: str) -> None:
    """Queue the CRM push for a new assignment, only when the workspace has somewhere to push to."""
    try:
        if not connected_push_providers(tenant_id):
            return
        from app.integrations.prod import jobs
        jobs.enqueue("integration.push_assignment", {"tenant_id": tenant_id, "assignment_id": assignment_id}, tenant_id=tenant_id,
                     created_by="assignment", idempotency_key=f"push:{assignment_id}")
    except Exception as exc:  # the lead is already assigned and visible in the portal; a failed enqueue must not undo that
        logger.warning("CRM push enqueue failed for %s: %s", assignment_id, type(exc).__name__)


def _complete(lead: dict, facts: dict) -> dict:
    """The CRM gets everything found about the business, not only what the shared record holds."""
    out = {**{k: v for k, v in facts.items() if v not in (None, "", [], {})}, **{k: v for k, v in lead.items() if v not in (None, "")}}
    out["email"] = lead.get("email") or facts.get("email")
    out["phone"] = lead.get("phone_e164") or lead.get("phone") or lead.get("phone_normalized") or facts.get("phone_from_web")
    out["company_name"] = lead.get("company_name") or lead.get("name")
    first, _, last = str(facts.get("owner_name") or lead.get("owner_name") or "").strip().partition(" ")
    if first:
        out["first_name"], out["last_name"] = first, last
    return {k: v for k, v in out.items() if v not in (None, "")}

async def _facts(tenant_id: str, lead_ids: list[str]) -> dict[str, dict]:
    """The complete lead by id, as it is handed to another system."""
    leads = (await aexec(_sb().table("leads_global").select("*").in_("id", lead_ids))).data or []
    found = (await aexec(_sb().table("enrichment").select("lead_id,email,phone_from_web,owner_name,emails,services,social_links,booking_platform")
                         .in_("lead_id", lead_ids))).data or []
    facts = {str(f["lead_id"]): f for f in found}
    return {str(x["id"]): _complete(x, facts.get(str(x["id"]), {})) for x in leads}


async def push_rows(tenant_id: str, assignments: list[dict]) -> None:
    """Google Sheets takes a whole group in one write. ``push_assignment`` then sees these as delivered and skips them."""
    from app.integrations.prod import google_sheets
    from app.integrations.prod.connectors import _config, select_connection
    selected = await offload(select_connection, tenant_id, "google_sheets")
    if not selected or not assignments:
        return
    sent = (await aexec(_sb().table("integration_deliveries").select("assignment_id").eq("tenant_id", tenant_id).eq("provider", "google_sheets")
                        .eq("status", "delivered").in_("assignment_id", [str(a["id"]) for a in assignments]))).data or []
    done = {str(r["assignment_id"]) for r in sent}
    todo = [a for a in assignments if str(a["id"]) not in done]
    if not todo:
        return
    leads = await _facts(tenant_id, [str(a["lead_id"]) for a in todo])
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        r = await google_sheets.append(client, selected, _config(selected), [google_sheets.row(leads.get(str(a["lead_id"]), {}), a) for a in todo])
    ok = r.status_code < 400
    for a in todo:
        await offload(_delivery, {"tenant_id": tenant_id, "assignment_id": str(a["id"]), "provider": "google_sheets", "attempt": 1,
                                  "status": "delivered" if ok else "failed", "http_code": r.status_code, "error": None if ok else r.text[:500],
                                  "payload": {"lead_id": a["lead_id"]}})
    if not ok:
        raise RuntimeError(f"google_sheets delivery returned HTTP {r.status_code}")


WEBHOOKS = ("webhook", "generic_http", "zapier", "make", "n8n")


async def _post_webhook(client: httpx.AsyncClient, cfg: dict, event: str, assignment: dict, lead: dict) -> httpx.Response:
    url, secret = str(cfg.get("url") or "").strip(), str(cfg.get("secret") or "").strip()
    if not url:
        raise ValueError("webhook URL is required")
    if not secret:
        raise ValueError("webhook secret is required")
    reason = await assert_public_url(url)
    if reason:
        raise ValueError(f"unsafe webhook URL: {reason}")
    payload = {"event": event, "timestamp": int(time.time()), "assignment": assignment, "lead": lead}
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    headers = {"content-type": "application/json", "x-leadx-timestamp": str(payload["timestamp"]),
               "x-leadx-signature": hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()}
    return await client.post(url, content=body, headers=headers)


async def send_update(tenant_id: str, assignments: list[dict]) -> int:
    """Details found after delivery go to webhooks as ``lead.updated``.

    shortcut: CRMs and Google Sheets are not updated; a second push would add a duplicate record there."""
    from app.integrations.prod.connectors import _config, select_connection
    providers = [p for p in await offload(connected_push_providers, tenant_id) if p in WEBHOOKS]
    sent = 0
    if not providers or not assignments:
        return sent
    leads = await _facts(tenant_id, [str(a["lead_id"]) for a in assignments])
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        for p in providers:
            selected = await offload(select_connection, tenant_id, p)
            for a in assignments if selected else []:
                try:
                    r = await _post_webhook(client, _config(selected), "lead.updated", a, leads.get(str(a["lead_id"]), {}))
                    sent += r.status_code < 400
                except Exception as exc:
                    logger.warning("lead update not sent provider=%s: %s", p, type(exc).__name__)
    return sent


async def push_assignment(tenant_id:str, assignment_id:str)->dict:
    rows=(await aexec(_sb().table("lead_assignments").select("id,lead_id,tier,stage_id").eq("id",assignment_id).eq("tenant_id",tenant_id).limit(1))).data or []
    if not rows: return {"ok":False,"error":"assignment_not_found"}
    a=rows[0]
    lead=(await _facts(tenant_id, [str(a["lead_id"])])).get(str(a["lead_id"]), {})
    saved=(await aexec(_sb().table("integration_field_maps").select("provider,mapping,stage_mapping,auto_push").eq("tenant_id",tenant_id))).data or []
    by_provider={m["provider"]:m for m in saved}
    # A connected CRM or webhook pushes every new lead by default; a saved field map with auto_push=false opts that provider out.
    # Before, only providers with an auto_push field map pushed, and no screen creates one, so connecting HubSpot did nothing.
    connected=await offload(connected_push_providers, tenant_id)
    maps=[by_provider.get(p) or {"provider":p,"mapping":{},"stage_mapping":{},"auto_push":True} for p in connected]
    maps=[m for m in maps if m.get("auto_push") is not False]+[m for m in saved if m.get("auto_push") is True and m["provider"] not in connected]
    results=[]
    for m in maps:
        p=m["provider"]
        if (await offload(_delivery_lookup, tenant_id,assignment_id,p)):
            results.append({"provider":p,"ok":True,"status":"already_delivered"}); continue
        from app.integrations.prod.connectors import _config, select_connection
        selected = await offload(select_connection, tenant_id, p)
        if not selected: continue
        cfgrows=[selected]
        cfg=_config(selected)
        try:
            prior=(await aexec(_sb().table("integration_deliveries").select("attempt").eq("tenant_id",tenant_id).eq("assignment_id",assignment_id).eq("provider",p).order("attempt",desc=True).limit(1))).data or []
            attempt=int(prior[0].get("attempt") or 0)+1 if prior else 1
        except Exception:
            attempt=1
        delivery=(await offload(_delivery, {"tenant_id":tenant_id,"assignment_id":assignment_id,"provider":p,"status":"pending","attempt":attempt,"payload":{"lead_id":a["lead_id"]}}))
        did=delivery.get("id")
        try:
            from app.integrations.prod.crm_delivery import execute_crm_delivery, make_request
            if p in {"salesforce", "hubspot", "pipedrive", "close", "gohighlevel"}:
                stable_event_id = f"assignment:{assignment_id}:delivery:{p}"
                request = make_request(
                    tenant_id=tenant_id, assignment_id=assignment_id, lead_id=str(a["lead_id"]),
                    provider=p, stable_event_id=stable_event_id, lead=lead, assignment=a,
                    mapping=m.get("mapping") or {}, payload_hash=None,
                )
                delivery_result = await execute_crm_delivery(request, cfg)
                result_data = delivery_result.as_dict()
                ok = bool(delivery_result.ok)
                if ok:
                    class _Response:
                        status_code = delivery_result.status_code or 200
                        content = b"1" if delivery_result.external_id else b""
                        def json(self): return {"id": delivery_result.external_id} if delivery_result.external_id else {}
                    if p in ("hubspot", "gohighlevel"):
                        _link_after_push(tenant_id, assignment_id, a["lead_id"], p, cfgrows[0].get("external_account_id") or cfg.get("location_id") or cfg.get("portal_id"), _Response())
                await offload(_update_delivery, did, {
                    "status": "delivered" if ok else "failed",
                    "http_code": delivery_result.status_code,
                    "error": None if ok else delivery_result.safe_error_detail,
                })
                try:
                    from app.integrations.prod.data_plane import record_delivery_outcome
                    await offload(
                        record_delivery_outcome,
                        tenant_id=tenant_id, assignment_ids=[assignment_id], destination=p,
                        ok=ok, error=delivery_result.safe_error_detail,
                        provider_operation_id=delivery_result.provider_operation_id,
                    )
                except Exception:
                    logger.debug("CRM outbox outcome projection skipped", exc_info=True)
                result_data["status"] = delivery_result.status_code or ("delivered" if ok else "failed")
                results.append(result_data)
                if not ok:
                    raise RuntimeError(delivery_result.safe_error_detail or delivery_result.safe_error_code or f"{p} delivery failed")
                continue
            async with httpx.AsyncClient(timeout=15,follow_redirects=False) as c:
                if p in WEBHOOKS:
                    r = await _post_webhook(c, cfg, "lead.assigned", a, lead)
                elif p == "google_sheets":
                    from app.integrations.prod import google_sheets
                    r = await google_sheets.append(c, selected, cfg, [google_sheets.row(lead, a)])
                else:
                    continue
            ok=r.status_code<400
            await offload(_update_delivery, did,{"status":"delivered" if ok else "failed","http_code":r.status_code,"error":None if ok else r.text[:500]})
            results.append({"provider":p,"ok":ok,"status":r.status_code})
            if not ok: raise RuntimeError(f"{p} delivery returned HTTP {r.status_code}")
        except Exception as e:
            await offload(_update_delivery, did,{"status":"failed","error":str(e)[:500]})
            logger.warning("integration push failed tenant=%s assignment=%s provider=%s: %s",tenant_id,assignment_id,p,e)
            results.append({"provider":p,"ok":False,"error":str(e)[:300]})
    failed=[x for x in results if not x.get("ok")]
    if failed: raise RuntimeError("integration delivery failed: "+json.dumps(failed)[:1000])
    return {"ok":True,"results":results}
