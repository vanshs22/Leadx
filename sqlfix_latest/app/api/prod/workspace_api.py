"""Self-serve workspace creation: a verified user with no workspace gets one on the Free plan.

Before this, a self-serve signup verified its email and then hit "not linked to a client workspace" because only an operator
could create tenants. Invited users are left alone (they join the inviting workspace through /accept-invite)."""
from __future__ import annotations

import logging
import os
import re
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.plans import PLAN_LIMITS, list_limit
from app.memory.supabase_client import get_supabase
from app.middleware.auth import AuthedUser, require_auth_only
from app.services.aio import offload

logger = logging.getLogger("lead_engine.workspace")
router = APIRouter(prefix="/auth/workspace", tags=["self-serve"])


class WorkspaceRequest(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")  # who sent them


def default_name(email: str) -> str:
    domain = (email.split("@", 1)[1] if "@" in email else "").split(".")[0]
    free = {"gmail", "yahoo", "outlook", "hotmail", "icloud", "proton", "protonmail", "aol", "live", "gmx", "zoho", "yandex", "mail"}
    if domain and domain not in free:
        return re.sub(r"[-_]+", " ", domain).title()
    return f"{email.split('@', 1)[0][:40]}'s workspace"


def _confirmed(sb, user_id: str) -> bool:
    user = sb.auth.admin.get_user_by_id(user_id)
    user = getattr(user, "user", user)
    return bool(getattr(user, "email_confirmed_at", None) or (user.get("email_confirmed_at") if isinstance(user, dict) else None))


def _note_referrer(sb, tenant_id: str, email: str, ref: str) -> None:
    """Remember who brought them, unless that workspace is their own. Never stops a signup."""
    try:
        referrer = str(UUID(ref))
        if not sb.table("tenants").select("id").eq("id", referrer).limit(1).execute().data:
            return
        if sb.table("tenant_members").select("tenant_id").eq("tenant_id", referrer).ilike("email", email).limit(1).execute().data:
            return
        sb.table("tenants").update({"referred_by": referrer}).eq("id", tenant_id).execute()
    except Exception as exc:
        logger.warning("referrer not saved: %s", type(exc).__name__)


def _create(user_id: str, email: str, name: str | None, ref: str | None = None) -> dict:
    from app.integrations.prod.tenant_users import _bind_member
    sb = get_supabase()
    existing = (sb.table("tenant_members").select("tenant_id").eq("auth_user_id", user_id).eq("status", "active").limit(1).execute().data or [])
    if existing:  # idempotent: a retry or a second tab never creates a second workspace
        return {"tenant_id": existing[0]["tenant_id"], "created": False}
    if not _confirmed(sb, user_id):
        raise HTTPException(403, "Verify your email before creating a workspace")
    invites = (sb.table("tenant_invites").select("id").ilike("email", email).eq("status", "pending").limit(1).execute().data or [])
    if invites:
        raise HTTPException(409, "You have a pending team invite. Open the invite link from your email to join that workspace.")
    # Opening in steps: LEADX_MAX_WORKSPACES=5, then 25, then unset.
    seats = int(os.getenv("LEADX_MAX_WORKSPACES") or 0)
    if seats and (sb.table("tenants").select("id", count="exact").is_("parent_tenant_id", "null").limit(1).execute().count or 0) >= seats:
        raise HTTPException(409, "All places are taken for now. We open more soon and keep your account.")
    tenant = (sb.table("tenants").insert({
        "name": (name or "").strip() or default_name(email),
        "plan": "free",
        "leads_per_month_limit": PLAN_LIMITS["free"],
        "list_leads_per_month_limit": list_limit("free"),
        "allow_tier_b": False,
        "delivery_channel": "portal",
        "delivery_config": {},
    }).execute().data or [None])[0]
    if not tenant:
        raise HTTPException(500, "Could not create the workspace")
    try:
        _bind_member(sb, tenant["id"], user_id, email, "owner", None)
    except Exception:
        sb.table("tenants").delete().eq("id", tenant["id"]).execute()  # no orphan tenant if the membership write fails
        raise
    if ref:
        _note_referrer(sb, tenant["id"], email, ref)
    logger.info("self-serve workspace created tenant=%s", tenant["id"])
    return {"tenant_id": tenant["id"], "created": True}


@router.post("")
async def create_workspace(body: WorkspaceRequest, user: AuthedUser = Depends(require_auth_only)):
    email = (user.email or "").strip().lower()
    if not user.user_id or not email:
        raise HTTPException(401, "Sign in again")
    return {"ok": True, **(await offload(_create, user.user_id, email, body.name, body.ref))}
