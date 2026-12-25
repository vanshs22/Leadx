"""Bulk orders (500 to 50,000 leads): how many exist, order, follow, stop, receipt, and a streamed export of any size."""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
from typing import Any, AsyncIterator, Awaitable, Callable, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.prod.engine_api import require_writer
from app.integrations.prod import bulk_orders
from app.integrations.prod.quota import quota
from app.integrations.prod.suppression import opted_out_emails
from app.middleware.auth import TenantContext, assert_tenant_match, require_admin, require_tenant
from app.services import shared_cache

logger = logging.getLogger("lead_engine.bulk_orders_api")
router = APIRouter(prefix="/crm", tags=["bulk-orders"], dependencies=[Depends(require_tenant)])

_counts: dict[str, dict] = {}                  # finished counts of this process; Redis shares them when it is configured
_counting: dict[str, asyncio.Task] = {}
_COLUMNS = ("company", "owner", "phone", "email", "email_status", "website", "address", "city", "state", "industry", "tier", "score", "stage",
            "booking", "priority", "source", "delivered_at",
            "owner_title", "team", "email_guess_unverified")


class Order(BaseModel):
    vertical: str = Field(min_length=2, max_length=80)
    country: str = Field(pattern=r"^[A-Z]{2}$")
    region: Optional[str] = Field(default=None, max_length=10, pattern=r"^[A-Za-z0-9]*$")
    city: Optional[str] = Field(default=None, max_length=80)
    require_contact: Literal["any", "phone", "email", "website"] = "any"
    requested: int = Field(ge=1, le=50_000)
    fill_in: bool = True
    key: str = Field(min_length=8, max_length=80, description="Same key, same order: a repeated click never orders twice.")


class Change(BaseModel):
    action: Literal["stop", "resume", "fill_on", "fill_off"]


async def _slow(name: str, tenant_id: str, look_up: Callable[..., Awaitable[dict]], vertical: str, country: str, region: str, city: str,
                per_hour: int = 60, only_when_idle: bool = False) -> Optional[dict]:
    """A country-wide look-up takes up to a minute the first time. None means still working; the answer is shared by all customers for a week."""
    from app.integrations.prod.open_data import latest_release, taxonomy_terms
    if not taxonomy_terms(vertical):
        raise HTTPException(422, "Type an industry, for example dentist.")
    key = ":".join([name, await latest_release(), vertical.strip().lower(), country, region.upper(), city.strip().lower()])
    found = _counts.get(key) or await asyncio.to_thread(shared_cache.get_json, key)
    if found:
        return found
    task = _counting.get(key)
    if task is None:
        from app.middleware.rate_limit import check_rate_limit
        if only_when_idle and any(not other.done() for other in _counting.values()):
            raise HTTPException(429, "Someone else is counting. Try again in a minute.")
        check_rate_limit(tenant_id, "bulk_count", per_hour, 3600)
        task = _counting[key] = asyncio.create_task(look_up(vertical, country, region or None, city or None))
    done, _ = await asyncio.wait({task}, timeout=5)
    if not done:
        return None
    _counting.pop(key, None)
    if task.exception():
        logger.warning("%s failed: %s", name, type(task.exception()).__name__)
        raise HTTPException(503, "The business source did not answer. Try again in a minute.")
    if len(_counts) > 5000:
        _counts.clear()
    _counts[key] = task.result()
    await asyncio.to_thread(shared_cache.set_json, key, task.result(), 7 * 86400)
    return task.result()


@router.get("/{tenant_id}/bulk-orders/count")
async def count(tenant_id: UUID, vertical: str = Query(min_length=2, max_length=80), country: str = Query(pattern=r"^[A-Z]{2}$"),
                region: str = Query("", max_length=10, pattern=r"^[A-Za-z0-9]*$"), city: str = Query("", max_length=80), ctx: TenantContext = Depends(require_tenant)):
    """How many businesses exist. Answers "counting" while it works, and the page asks again."""
    assert_tenant_match(ctx, tenant_id)
    from app.integrations.prod.open_data import count_country
    found = await _slow("bulk_count", ctx.tenant_id, count_country, vertical, country, region, city)
    if found is None:
        return {"status": "counting"}
    return {"status": "ready", **found, "quota_left": (await asyncio.to_thread(quota, bulk_orders._sb(), str(tenant_id)))["list"]["left"]}


@router.get("/{tenant_id}/bulk-orders/more-places")
async def more(tenant_id: UUID, vertical: str = Query(min_length=2, max_length=80), country: str = Query(pattern=r"^[A-Z]{2}$"),
               region: str = Query("", max_length=10, pattern=r"^[A-Za-z0-9]*$"), city: str = Query("", max_length=80), ctx: TenantContext = Depends(require_tenant)):
    """Where to go on when a search is used up. Suggestions only: nothing outside the customer's search is ever delivered without a click."""
    assert_tenant_match(ctx, tenant_id)
    from app.integrations.prod.open_data import more_places
    found = await _slow("more_places", ctx.tenant_id, more_places, vertical, country, region, city)
    return {"status": "ready", **found} if found is not None else {"status": "counting"}


@router.post("/{tenant_id}/bulk-orders")
def create(tenant_id: UUID, body: Order, ctx: TenantContext = Depends(require_writer)):
    assert_tenant_match(ctx, tenant_id)
    wanted = body.model_dump(exclude={"key"})
    wanted |= {"vertical": body.vertical.strip().lower(), "region": (body.region or "").upper() or None, "city": (body.city or "").strip() or None}
    try:
        return bulk_orders.receipt(bulk_orders.create(str(tenant_id), key=body.key, created_by=ctx.user_id, **wanted))
    except bulk_orders.OrderError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/{tenant_id}/bulk-orders")
def list_orders(tenant_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    rows = bulk_orders._sb().table("bulk_orders").select("*").eq("tenant_id", str(tenant_id)).order("created_at", desc=True).limit(20).execute().data or []
    return {"orders": [bulk_orders.receipt(r) for r in rows]}


def _order(tenant_id: UUID, order_id: UUID) -> dict:
    order = bulk_orders.get(str(tenant_id), str(order_id))
    if not order:
        raise HTTPException(404, "order not found")
    return order


@router.get("/{tenant_id}/bulk-orders/{order_id}")
def one(tenant_id: UUID, order_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    return bulk_orders.receipt(_order(tenant_id, order_id))


@router.post("/{tenant_id}/bulk-orders/{order_id}/change")
def change(tenant_id: UUID, order_id: UUID, body: Change, ctx: TenantContext = Depends(require_writer)):
    assert_tenant_match(ctx, tenant_id)
    return bulk_orders.receipt(bulk_orders.change(_order(tenant_id, order_id), body.action))


def _cell(value: Any) -> Any:
    """A business name such as =HYPERLINK(...) must not run as a formula in Excel. Phone numbers keep their +."""
    text = "" if value is None else str(value)
    return "'" + text if re.match(r"[=@\t\r]|[+-](?![\d (]+$)", text) else text


async def _csv(tenant_id: str, **filters: Any) -> AsyncIterator[str]:
    after = None
    yield ",".join(_COLUMNS) + "\r\n"
    while True:
        args = {"p_tenant_id": tenant_id, "p_after": after, "p_limit": 2000, **filters}
        rows = (await asyncio.to_thread(lambda: bulk_orders._sb().rpc("leadx_export_leads", args).execute())).data or []
        opted = await asyncio.to_thread(opted_out_emails, [r.get("email_guess_unverified") for r in rows])
        for r in rows:
            if str(r.get("email_guess_unverified") or "").lower() in opted:
                r["email_guess_unverified"] = None
        out = io.StringIO()
        csv.writer(out).writerows([_cell(r.get(c)) for c in _COLUMNS] for r in rows)
        yield out.getvalue()
        if len(rows) < 2000:
            return
        after = rows[-1]["id"]


@router.get("/{tenant_id}/leads-export.csv")
def export(tenant_id: UUID, order_id: Optional[UUID] = None, stage: Optional[str] = None, tier: Optional[str] = None, ctx: TenantContext = Depends(require_admin)):
    """Every matching lead, streamed 2,000 rows at a time, with no upper limit."""
    assert_tenant_match(ctx, tenant_id)
    rows = _csv(str(tenant_id), p_order_id=str(order_id) if order_id else None, p_stage=stage or None, p_tier=tier or None)
    return StreamingResponse(rows, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="leads.csv"'})
