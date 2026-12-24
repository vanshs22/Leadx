"""Support looks at a customer's workspace: read only, 30 minutes, with a reason, and always on record."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from app.api.prod.session_api import _clear_cookie, _set_cookie
from app.memory.supabase_client import get_supabase
from app.middleware.auth import SUPPORT_VIEW_COOKIE
from app.middleware.platform_auth import PlatformAdmin, require_platform_admin

router = APIRouter(prefix="/platform/support-views", tags=["platform-admin"])


class Start(BaseModel):
    tenant_id: UUID
    reason: str = Field(min_length=5, max_length=300)


def _end(admin_id: str) -> None:
    get_supabase().table("support_views").update({"ended_at": datetime.now(timezone.utc).isoformat()}).eq("admin_user_id", admin_id).is_("ended_at", "null").execute()


@router.post("")
def start(body: Start, request: Request, response: Response, admin: PlatformAdmin = Depends(require_platform_admin)):
    from app.integrations.prod.platform_control import audit
    reason = body.reason.strip()
    if len(reason) < 5:
        raise HTTPException(422, "Write why you need to look.")
    sb = get_supabase()
    if not (sb.table("tenants").select("id").eq("id", str(body.tenant_id)).limit(1).execute().data or []):
        raise HTTPException(404, "Workspace not found")
    _end(admin.user_id)  # one at a time
    view = sb.table("support_views").insert({"admin_user_id": admin.user_id, "tenant_id": str(body.tenant_id), "reason": reason}).execute().data[0]
    audit("support_view.started", tenant_id=str(body.tenant_id), actor_id=admin.user_id, actor_type="platform_admin", resource_type="support_view",
          resource_id=view["id"], ip=request.client.host if request.client else None)
    # Lives longer than the view, so that an expired view says so instead of opening the operator's own workspace.
    _set_cookie(response, SUPPORT_VIEW_COOKIE, view["id"], max_age=12 * 3600, httponly=True)
    return {"ok": True, "expires_at": view.get("expires_at")}


@router.delete("")
def stop(response: Response, admin: PlatformAdmin = Depends(require_platform_admin)):
    _end(admin.user_id)
    _clear_cookie(response, SUPPORT_VIEW_COOKIE, httponly=True)
    return {"ok": True}


@router.get("")
def past(tenant_id: UUID | None = None, limit: int = Query(50, ge=1, le=200), admin: PlatformAdmin = Depends(require_platform_admin)):
    q = get_supabase().table("support_views").select("id,admin_user_id,tenant_id,reason,started_at,expires_at,ended_at")
    if tenant_id:
        q = q.eq("tenant_id", str(tenant_id))
    return {"views": q.order("started_at", desc=True).limit(limit).execute().data or []}
