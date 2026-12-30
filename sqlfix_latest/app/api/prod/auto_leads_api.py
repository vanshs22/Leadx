"""Automatic leads: a customer chooses who to reach, how many and how often; the worker does the rest."""
from __future__ import annotations

from typing import Any, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.prod.engine_api import require_writer
from app.core.runtime_config import MAX_LEADS_PER_RUN
from app.integrations.prod import bulk_orders, schedules
from app.core.plans import wants_proof
from app.integrations.prod.discovery_requests import find_or_create_icp
from app.integrations.prod.open_data import taxonomy_terms
from app.middleware.auth import TenantContext, assert_tenant_match, require_tenant

router = APIRouter(prefix="/crm", tags=["automatic-leads"], dependencies=[Depends(require_tenant)])
MAX_PER_WORKSPACE = 20
Every = Literal[24, 168, 720]


class New(BaseModel):
    kind: Literal["list", "verified"]
    vertical: str = Field(min_length=2, max_length=80)
    country: str = Field(pattern=r"^[A-Z]{2}$")
    region: str = Field(default="", max_length=10, pattern=r"^[A-Za-z0-9]*$")
    city: str = Field(default="", max_length=80)
    offer: str = Field(default="", max_length=80, description="What the customer sells.")
    require_contact: Literal["any", "phone", "email", "website"] = "any"
    amount: int = Field(ge=1, le=50_000)
    every_hours: Every = 168
    require_need: Optional[bool] = None  # True: proven leads. None: what the plan is for
    nearby: bool = False  # list leads: when a place is used up, go on with the nearest city


class Edit(BaseModel):
    amount: Optional[int] = Field(default=None, ge=1, le=50_000)
    every_hours: Optional[Every] = None
    active: Optional[bool] = None


def _mine(tenant_id: str) -> list[dict]:
    return (schedules._sb().table(schedules.TABLE).select("*").eq("tenant_id", tenant_id).like("created_by", "customer:%")
            .order("created_at", desc=True).limit(MAX_PER_WORKSPACE).execute().data or [])


def _view(row: dict) -> dict[str, Any]:
    params, last = row.get("params") or {}, row.get("last_result") or {}
    out = {"id": row["id"], "kind": row["kind"], "vertical": row["industry"], "country": params.get("country"), "region": params.get("region") or "", "city": params.get("city") or "",
           "amount": row["target_new_leads"], "every_hours": row["interval_hours"], "active": row["active"], "next_run_at": row["next_run_at"], "last_run_at": row.get("last_run_at"),
           "status": row.get("last_status"), "delivered": None, "wanted": None, "used_up": False,
           "nearby": bool(params.get("nearby")), "added": [a.get("city") for a in params.get("added") or []]}
    if last.get("order_id"):
        order = bulk_orders.get(row["tenant_id"], last["order_id"])
        if order:
            out |= {"status": order["status"], "delivered": order["delivered"], "wanted": order["requested"],
                    "used_up": order["status"] == "completed" and order["delivered"] < order["requested"]}
    elif last.get("request_id"):
        found = (schedules._sb().table("discovery_requests").select("status,assigned_count,requested_leads").eq("id", last["request_id"]).eq("tenant_id", row["tenant_id"]).limit(1).execute().data or [None])[0]
        if found:
            got = int(found.get("assigned_count") or 0)
            out |= {"status": found["status"], "delivered": got, "wanted": found["requested_leads"], "used_up": found["status"] == "completed" and got < found["requested_leads"]}
    return out


@router.get("/{tenant_id}/auto-leads")
def list_auto(tenant_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    return {"rows": [_view(r) for r in _mine(str(tenant_id))]}


@router.post("/{tenant_id}/auto-leads")
def create_auto(tenant_id: UUID, body: New, ctx: TenantContext = Depends(require_writer)):
    assert_tenant_match(ctx, tenant_id)
    tid, vertical, city, region = str(tenant_id), body.vertical.strip().lower(), body.city.strip(), body.region.upper()
    if not taxonomy_terms(vertical):
        raise HTTPException(422, "Type an industry, for example dentist.")
    if body.kind == "verified" and not (city or region):
        raise HTTPException(422, "Choose a state or a city.")
    if body.kind == "verified" and body.amount > MAX_LEADS_PER_RUN:
        raise HTTPException(422, f"Choose {MAX_LEADS_PER_RUN} or fewer each time.")
    mine = _mine(tid)
    if len(mine) >= MAX_PER_WORKSPACE:
        raise HTTPException(422, f"You can have {MAX_PER_WORKSPACE} at the same time. Remove one first.")
    if any((r["kind"], r["industry"], (r.get("params") or {}).get("country"), (r.get("params") or {}).get("region") or "", ((r.get("params") or {}).get("city") or "").lower())
           == (body.kind, vertical, body.country, region, city.lower()) for r in mine):
        raise HTTPException(422, "You already have this one. Change its amount instead.")
    offer = "_".join(body.offer.lower().split()) or "lead_gen_service"
    locations = [", ".join(x for x in (city, region or (body.country if body.country != "US" else "")) if x)] if city or region else []
    icp_id = None
    if body.kind == "verified":
        sb = schedules._sb()
        plan = (sb.table("tenants").select("plan").eq("id", tid).limit(1).execute().data or [{}])[0].get("plan")
        icp_id = find_or_create_icp(sb, tid, vertical=vertical, geos=locations, keywords=[], offer=offer, require_need=wants_proof(plan, body.require_need))
    row = schedules.create_schedule(tenant_id=tid, name=f"{vertical} {locations[0] if locations else body.country}"[:120], kind=body.kind, icp_id=icp_id, industry=vertical, locations=locations,
                                    params={"country": body.country, "region": region or None, "city": city or None, "offer": offer, "require_contact": body.require_contact,
                                            "nearby": body.nearby and body.kind == "list"},
                                    target_new_leads=body.amount, interval_hours=body.every_hours, created_by=f"customer:{ctx.user_id}")
    schedules.fire(row)  # the first round starts now, not at the next tick
    return _view(schedules.get_schedule(row["id"]) or row)


def _own(tenant_id: UUID, schedule_id: UUID) -> dict:
    row = next((r for r in _mine(str(tenant_id)) if r["id"] == str(schedule_id)), None)
    if not row:
        raise HTTPException(404, "not found")
    return row


@router.patch("/{tenant_id}/auto-leads/{schedule_id}")
def edit_auto(tenant_id: UUID, schedule_id: UUID, body: Edit, ctx: TenantContext = Depends(require_writer)):
    assert_tenant_match(ctx, tenant_id)
    row = _own(tenant_id, schedule_id)
    if row["kind"] == "verified" and (body.amount or 0) > MAX_LEADS_PER_RUN:
        raise HTTPException(422, f"Choose {MAX_LEADS_PER_RUN} or fewer each time.")
    change: dict[str, Any] = {"target_new_leads": body.amount, "interval_hours": body.every_hours, "active": body.active}
    if body.active or body.every_hours:  # keep the rhythm since the last round; a pause and resume is not an extra round
        from datetime import datetime, timedelta
        last = datetime.fromisoformat(str(row["last_run_at"]).replace("Z", "+00:00")) if row.get("last_run_at") else schedules._now()
        change["next_run_at"] = max(schedules._now(), last + timedelta(hours=body.every_hours or row["interval_hours"])).isoformat()
    return _view(schedules.update_schedule(row["id"], **change))


@router.delete("/{tenant_id}/auto-leads/{schedule_id}")
def delete_auto(tenant_id: UUID, schedule_id: UUID, ctx: TenantContext = Depends(require_writer)):
    assert_tenant_match(ctx, tenant_id)
    schedules.delete_schedule(_own(tenant_id, schedule_id)["id"])
    return {"ok": True}
