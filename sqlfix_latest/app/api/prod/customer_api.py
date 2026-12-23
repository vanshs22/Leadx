"""What a customer's own programs and AI assistants can call: API keys, a small read API, an MCP endpoint and the status page.

A key is shown once and stored as a SHA-256 hash. It reads one workspace and can write nothing.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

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


@router.get("/crm/{tenant_id}/api-keys")
async def list_keys(tenant_id: str, ctx: TenantContext = Depends(require_tenant)):
    _owner(ctx, tenant_id)
    rows = (await aexec(get_supabase().table("leadx_api_keys").select("id,label,created_at,last_used_at,revoked_at")
                        .eq("tenant_id", tenant_id).order("created_at", desc=True).limit(50))).data or []
    return {"keys": rows}


@router.post("/crm/{tenant_id}/api-keys")
async def create_key(tenant_id: str, body: KeyRequest, ctx: TenantContext = Depends(require_tenant)):
    _owner(ctx, tenant_id)
    sb = get_supabase()
    live = (await aexec(sb.table("leadx_api_keys").select("id").eq("tenant_id", tenant_id).is_("revoked_at", "null"))).data or []
    if len(live) >= MAX_KEYS:
        raise HTTPException(409, f"A workspace can have {MAX_KEYS} live keys. Remove one first.")
    key = "lx_" + secrets.token_urlsafe(32)
    await aexec(sb.table("leadx_api_keys").insert({"tenant_id": tenant_id, "key_hash": _hash(key), "label": body.label.strip()}))
    return {"key": key}


@router.delete("/crm/{tenant_id}/api-keys/{key_id}")
async def revoke_key(tenant_id: str, key_id: str, ctx: TenantContext = Depends(require_tenant)):
    _owner(ctx, tenant_id)
    await aexec(get_supabase().table("leadx_api_keys").update({"revoked_at": _now()}).eq("id", key_id).eq("tenant_id", tenant_id))
    return {"ok": True}


async def key_tenant(request: Request) -> str:
    """The workspace of the key in ``X-API-Key`` or ``Authorization: Bearer lx_…``."""
    key = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not key.startswith("lx_"):
        raise HTTPException(401, "API key required")
    sb = get_supabase()
    rows = (await aexec(sb.table("leadx_api_keys").select("id,tenant_id").eq("key_hash", _hash(key)).is_("revoked_at", "null").limit(1))).data or []
    if not rows:
        raise HTTPException(401, "Unknown or removed API key")
    await check_rate_limit_async(rows[0]["id"], "customer_api", 60, 60)
    await aexec(sb.table("leadx_api_keys").update({"last_used_at": _now()}).eq("id", rows[0]["id"]))
    return str(rows[0]["tenant_id"])


async def _leads(tenant_id: str, after: Optional[str] = None, limit: int = 100, tier: Optional[str] = None) -> dict:
    rows = (await aexec(get_supabase().rpc("leadx_export_leads", {
        "p_tenant_id": tenant_id, "p_after": after, "p_limit": max(1, min(int(limit), 1000)), "p_order_id": None,
        "p_stage": None, "p_tier": tier}))).data or []
    return {"leads": rows, "next_after": rows[-1]["id"] if len(rows) == max(1, min(int(limit), 1000)) else None}


async def _usage(tenant_id: str) -> dict:
    sb = get_supabase()
    plan = (await aexec(sb.table("tenants").select("plan,leads_per_month_limit").eq("id", tenant_id).limit(1))).data or [{}]
    period = datetime.now(timezone.utc).date().replace(day=1).isoformat()
    used = (await aexec(sb.table("usage_log").select("leads_delivered,rollover_credits").eq("tenant_id", tenant_id).eq("period", period).limit(1))).data or [{}]
    limit = int(plan[0].get("leads_per_month_limit") or 0) + int(used[0].get("rollover_credits") or 0)
    delivered = int(used[0].get("leads_delivered") or 0)
    return {"plan": plan[0].get("plan"), "month_limit": limit, "delivered": delivered, "remaining": max(0, limit - delivered)}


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


@router.post("/mcp")
async def mcp(request: Request, tenant_id: str = Depends(key_tenant)):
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
        result = {"tools": TOOLS}
    elif method == "tools/call" and params.get("name") in ("list_leads", "usage"):
        import json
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
