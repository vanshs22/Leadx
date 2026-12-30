"""What a customer's own programs and AI assistants can call: API keys, a small read API, an MCP endpoint and the status page.

A key is shown once and stored as a SHA-256 hash. It belongs to one workspace. It only reads, unless the owner creates it
with writing allowed: then it can also order leads, update a lead and add a contact.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from app.api.prod.bulk_orders_api import Order, place_order
from app.integrations.prod.quota import quota
from app.memory.supabase_client import get_supabase
from app.middleware.auth import TenantContext, assert_tenant_match, require_tenant
from app.middleware.rate_limit import check_rate_limit_async
from app.services.aio import aexec

router = APIRouter(tags=["customer-api"])
MAX_KEYS = 10


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _owner(ctx: TenantContext, tenant_id: str) -> None:
    assert_tenant_match(ctx, tenant_id)
    if ctx.role not in ("owner", "admin"):
        raise HTTPException(403, "Only an owner or admin can manage API keys")


class KeyRequest(BaseModel):
    label: str = Field("", max_length=80)
    can_write: bool = False


@router.get("/crm/{tenant_id}/api-keys")
async def list_keys(tenant_id: str, ctx: TenantContext = Depends(require_tenant)):
    _owner(ctx, tenant_id)
    rows = (await aexec(get_supabase().table("leadx_api_keys").select("*")  # can_write exists once its database file is applied
                        .eq("tenant_id", tenant_id).order("created_at", desc=True).limit(50))).data or []
    return {"keys": [{k: r.get(k) for k in ("id", "label", "created_at", "last_used_at", "revoked_at", "can_write")} for r in rows]}


@router.post("/crm/{tenant_id}/api-keys")
async def create_key(tenant_id: str, body: KeyRequest, ctx: TenantContext = Depends(require_tenant)):
    _owner(ctx, tenant_id)
    sb = get_supabase()
    live = (await aexec(sb.table("leadx_api_keys").select("id").eq("tenant_id", tenant_id).is_("revoked_at", "null"))).data or []
    if len(live) >= MAX_KEYS:
        raise HTTPException(409, f"A workspace can have {MAX_KEYS} live keys. Remove one first.")
    key = "lx_" + secrets.token_urlsafe(32)
    await aexec(sb.table("leadx_api_keys").insert({"tenant_id": tenant_id, "key_hash": _hash(key), "label": body.label.strip(),
                                                   **({"can_write": True} if body.can_write else {})}))
    return {"key": key}


@router.delete("/crm/{tenant_id}/api-keys/{key_id}")
async def revoke_key(tenant_id: str, key_id: str, ctx: TenantContext = Depends(require_tenant)):
    _owner(ctx, tenant_id)
    await aexec(get_supabase().table("leadx_api_keys").update({"revoked_at": _now()}).eq("id", key_id).eq("tenant_id", tenant_id))
    return {"ok": True}


async def _key_row(request: Request) -> dict:
    """The key in ``X-API-Key`` or ``Authorization: Bearer lx_…``."""
    key = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not key.startswith("lx_"):
        raise HTTPException(401, "API key required")
    sb = get_supabase()
    rows = (await aexec(sb.table("leadx_api_keys").select("*").eq("key_hash", _hash(key)).is_("revoked_at", "null").limit(1))).data or []
    if not rows:
        raise HTTPException(401, "Unknown or removed API key")
    await check_rate_limit_async(rows[0]["id"], "customer_api", 60, 60)
    await aexec(sb.table("leadx_api_keys").update({"last_used_at": _now()}).eq("id", rows[0]["id"]))
    return rows[0]


async def key_tenant(request: Request) -> str:
    """The workspace of the request's key. Also notes on the request whether that key may write."""
    row = await _key_row(request)
    getattr(request, "scope", {})["leadx_can_write"] = bool(row.get("can_write"))
    return str(row["tenant_id"])


async def key_can_write(request: Request, tenant_id: str = Depends(key_tenant)) -> bool:
    return bool(request.scope.get("leadx_can_write"))


READ_ONLY = "This key can only read. Create a key with writing allowed."


async def writing_tenant(tenant_id: str = Depends(key_tenant), can_write: bool = Depends(key_can_write)) -> str:
    if can_write is not True:
        raise HTTPException(403, READ_ONLY)
    return tenant_id


class NewContact(BaseModel):
    name: str = Field("", max_length=200)
    email: str = Field("", max_length=254)
    phone: str = Field("", max_length=40)
    title: str = Field("", max_length=120)
    company: str = Field("", max_length=200)


class LeadChange(BaseModel):
    priority: Optional[str] = Field(None, max_length=20)
    next_action_at: Optional[str] = Field(None, max_length=40)
    value_estimate: Optional[float] = None
    tags: Optional[list[str]] = Field(None, max_length=30)
    status: Optional[str] = Field(None, pattern="^(new|contacted|won|rejected)$")


async def _add_contact(tenant_id: str, contact: NewContact) -> dict:
    from app.integrations.prod.csv_import import _CONTACT_MAP, _build_index, _import_contacts
    row = contact.model_dump()
    if not (row["name"].strip() or row["email"].strip()):
        raise HTTPException(422, "Give a name or an email")
    return await _import_contacts(tenant_id, [row], _build_index(row, _CONTACT_MAP))


async def _change_lead(tenant_id: str, assignment_id: str, change: LeadChange) -> dict:
    payload = {k: v for k, v in change.model_dump().items() if v is not None}
    if not payload:
        raise HTTPException(422, "Nothing to change")
    try:
        assignment_id = str(UUID(assignment_id))
    except ValueError as exc:
        raise HTTPException(404, "Lead not found") from exc
    done = await aexec(get_supabase().table("lead_assignments").update(payload).eq("id", assignment_id).eq("tenant_id", tenant_id))
    if not done.data:
        raise HTTPException(404, "Lead not found")
    return {"ok": True, "updated": sorted(payload)}


async def _order_leads(tenant_id: str, order: Order) -> dict:
    return await asyncio.to_thread(place_order, tenant_id, order, "api")


@router.post("/v1/orders")
async def api_order(body: Order, tenant_id: str = Depends(writing_tenant)):
    return await _order_leads(tenant_id, body)


@router.post("/v1/contacts")
async def api_contact(body: NewContact, tenant_id: str = Depends(writing_tenant)):
    return await _add_contact(tenant_id, body)


@router.patch("/v1/leads/{assignment_id}")
async def api_change_lead(assignment_id: str, body: LeadChange, tenant_id: str = Depends(writing_tenant)):
    return await _change_lead(tenant_id, assignment_id, body)


async def _leads(tenant_id: str, after: Optional[str] = None, limit: int = 100, tier: Optional[str] = None) -> dict:
    rows = (await aexec(get_supabase().rpc("leadx_export_leads", {
        "p_tenant_id": tenant_id, "p_after": after, "p_limit": max(1, min(int(limit), 1000)), "p_order_id": None,
        "p_stage": None, "p_tier": tier}))).data or []
    return {"leads": rows, "next_after": rows[-1]["id"] if len(rows) == max(1, min(int(limit), 1000)) else None}


async def _usage(tenant_id: str) -> dict:
    sb = get_supabase()
    plan = (await aexec(sb.table("tenants").select("plan").eq("id", tenant_id).limit(1))).data or [{}]
    both = await asyncio.to_thread(quota, sb, tenant_id); v = both["verified"]
    return {"plan": plan[0].get("plan"), "month_limit": v["limit"] + v["extra"], "delivered": v["used"], "remaining": v["left"],
            "verified": v, "list": both["list"], "proven": both.get("proven")}


@router.get("/v1/leads")
async def api_leads(after: Optional[str] = None, limit: int = Query(100, ge=1, le=1000), tier: Optional[str] = Query(None, pattern="^[ABC]$"),
                    tenant_id: str = Depends(key_tenant)):
    return await _leads(tenant_id, after, limit, tier)


@router.get("/v1/usage")
async def api_usage(tenant_id: str = Depends(key_tenant)):
    return await _usage(tenant_id)


# ------------------------------------------------------------ AI assistants (Model Context Protocol, stateless HTTP)
TOOLS = [
    {"name": "list_leads", "description": "Leads delivered to this workspace, with contact details. Page with 'after'.",
     "inputSchema": {"type": "object", "properties": {"after": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                                                      "tier": {"type": "string", "enum": ["A", "B", "C"]}}}},
    {"name": "usage", "description": "This month's lead allowance: limit, delivered and remaining.", "inputSchema": {"type": "object", "properties": {}}},
]
WRITE_TOOLS = [
    {"name": "order_leads", "description": "Order leads by trade and place. Uses this month's allowance. 'key' makes a repeat safe.",
     "inputSchema": Order.model_json_schema()},
    {"name": "update_lead", "description": "Change a delivered lead: status, priority, tags, value or next action date.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}, **LeadChange.model_json_schema()["properties"]}}},
    {"name": "add_contact", "description": "Add a person to this workspace's contacts. Orders then skip them.",
     "inputSchema": NewContact.model_json_schema()},
]


@router.post("/mcp")
async def mcp(request: Request, tenant_id: str = Depends(key_tenant), can_write: bool = Depends(key_can_write)):
    try:
        msg = await request.json()
        method, rid = msg["method"], msg.get("id")
    except (ValueError, KeyError, TypeError, AttributeError):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    if rid is None:  # a notification expects no body
        return Response(status_code=202)
    params = msg.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "leadx", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS + (WRITE_TOOLS if can_write is True else [])}
    elif method == "tools/call" and params.get("name") in {t["name"] for t in WRITE_TOOLS}:
        args = dict(params.get("arguments") or {})
        try:
            await writing_tenant(tenant_id, can_write)
            if params["name"] == "order_leads":
                data = await _order_leads(tenant_id, Order(**args))
            elif params["name"] == "add_contact":
                data = await _add_contact(tenant_id, NewContact(**args))
            else:
                data = await _change_lead(tenant_id, str(args.pop("id", "")), LeadChange(**args))
            result = {"content": [{"type": "text", "text": json.dumps(data, default=str)}]}
        except HTTPException as exc:
            result = {"content": [{"type": "text", "text": str(exc.detail)}], "isError": True}
        except (ValueError, TypeError):
            result = {"content": [{"type": "text", "text": "Invalid arguments"}], "isError": True}
    elif method == "tools/call" and params.get("name") in ("list_leads", "usage"):
        args = params.get("arguments") or {}
        try:
            data = await _usage(tenant_id) if params["name"] == "usage" else await _leads(
                tenant_id, args.get("after"), min(int(args.get("limit") or 50), 200), args.get("tier"))
            result = {"content": [{"type": "text", "text": json.dumps(data, default=str)}]}
        except (ValueError, TypeError):
            result = {"content": [{"type": "text", "text": "Invalid arguments"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Unknown method or tool"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


# ------------------------------------------------------------ public status
@router.get("/public/status")
async def status():
    """Whether the service works, with no counts or customer data."""
    database = queue = "ok"
    try:
        stale = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
        waiting = (await aexec(get_supabase().table("jobs").select("id").eq("status", "queued").lt("run_after", stale).limit(1))).data
        queue = "delayed" if waiting else "ok"
    except Exception:
        database = queue = "down"
    return {"api": "ok", "database": database, "background_jobs": queue, "checked_at": _now()}
