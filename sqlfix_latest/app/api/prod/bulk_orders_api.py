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
            "owner_title", "team", "email_guess_unverified",
            "other_emails", "other_phones", "services", "social_links")
# What each place expects to be handed: (its column name, our column).
_LAYOUTS = {
    "full": tuple((c, c) for c in _COLUMNS),
    "hubspot": (("First Name", "first_name"), ("Last Name", "last_name"), ("Email", "email"), ("Phone Number", "phone"), ("Company Name", "company"),
                ("Website URL", "website"), ("Street Address", "address"), ("City", "city"), ("State/Region", "state"), ("Job Title", "owner_title")),
    "instantly": (("email", "email"), ("first_name", "first_name"), ("last_name", "last_name"), ("company_name", "company"), ("website", "website"),
                  ("phone", "phone"), ("city", "city")),
    "calls": (("Company", "company"), ("Ask for", "owner"), ("Phone", "phone"), ("Other phones", "other_phones"), ("City", "city"),
              ("State", "state"), ("Online booking", "booking"), ("Notes", "notes")),
    "letters": (("Company", "company"), ("Attention", "owner"), ("Address", "address"), ("City", "city"), ("State", "state")),
}


class DontSend(BaseModel):
    lines: list[str] = Field(min_length=1, max_length=5000, description="Phone numbers, email addresses or websites already yours.")


class Order(BaseModel):
    vertical: str = Field(min_length=2, max_length=80)
    country: str = Field(pattern=r"^[A-Z]{2}$")
    region: Optional[str] = Field(default=None, max_length=10, pattern=r"^[A-Za-z0-9]*$")
    city: Optional[str] = Field(default=None, max_length=80)
    require_contact: Literal["any", "phone", "email", "website"] = "any"
    requested: int = Field(ge=1, le=50_000)
    fill_in: bool = True
    just_opened: bool = False  # only businesses a licence register says opened in the last six months
    offer_category: Optional[str] = Field(default=None, pattern=r"^(websites|booking|seo_ads|local_services|recruiting|leads|software|reviews|marketing)$", description="What the customer sells, so the same business is not handed to a rival seller.")
    key: str = Field(min_length=8, max_length=80, description="Same key, same order: a repeated click never orders twice.")


class Change(BaseModel):
    action: Literal["stop", "resume", "fill_on", "fill_off", "send"]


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


@router.get("/{tenant_id}/bulk-orders/parse")
def parse(tenant_id: UUID, q: str = Query(min_length=2, max_length=200), ctx: TenantContext = Depends(require_tenant)):
    """One line such as "new york hvac" as the order's trade and place. Nothing is ordered."""
    assert_tenant_match(ctx, tenant_id)
    from app.integrations.prod.nl_search import parse_order
    return parse_order(q)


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
    return place_order(str(tenant_id), body, ctx.user_id)


def place_order(tenant_id: str, body: Order, created_by: str) -> dict:
    """One way to place an order, for the screen and for the customer's own programs."""
    wanted = body.model_dump(exclude={"key", "just_opened"})
    if body.just_opened:
        wanted["opened_within_days"] = 180
    wanted |= {"vertical": body.vertical.strip().lower(), "region": (body.region or "").upper() or None, "city": (body.city or "").strip() or None}
    try:
        return bulk_orders.receipt(bulk_orders.create(tenant_id, key=body.key, created_by=created_by, **wanted))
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


def _details(tenant_id: str, assignment_ids: list[str]) -> dict[str, dict]:
    """What the export function does not return: every other email and phone, services and social links, by assignment."""
    sb, out = bulk_orders._sb(), {}
    for start in range(0, len(assignment_ids), 200):  # the ids travel in the address of the request
        owned = sb.table("lead_assignments").select("id,lead_id").eq("tenant_id", tenant_id).in_("id", assignment_ids[start:start + 200]).execute().data or []
        if not owned:
            continue
        facts = sb.table("enrichment").select("lead_id,emails,services,social_links,phones:raw_extraction->phones") \
            .in_("lead_id", [r["lead_id"] for r in owned]).execute().data or []
        by_lead = {str(f["lead_id"]): f for f in facts}
        out.update({str(r["id"]): by_lead.get(str(r["lead_id"]), {}) for r in owned})
    return out


def _join(values: Any) -> str:
    return "; ".join(dict.fromkeys(str(v) for v in values if v))


def _complete(row: dict, facts: dict, opted: set) -> dict:
    links = facts.get("social_links") or {}
    row["other_emails"] = _join(e for e in facts.get("emails") or [] if str(e).lower() != str(row.get("email") or "").lower() and str(e).lower() not in opted)
    row["other_phones"] = _join(p for p in facts.get("phones") or [] if p != row.get("phone"))
    row["services"] = _join(s if isinstance(s, str) else (s or {}).get("name") for s in facts.get("services") or [])
    row["social_links"] = _join(links.values() if isinstance(links, dict) else links)
    row["first_name"], _, row["last_name"] = str(row.get("owner") or "").strip().partition(" ")
    return row


async def _csv(tenant_id: str, layout: str = "full", **filters: Any) -> AsyncIterator[str]:
    after = None
    columns = _LAYOUTS[layout]
    head = io.StringIO()
    csv.writer(head).writerow(name for name, _ in columns)
    yield head.getvalue()
    while True:
        args = {"p_tenant_id": tenant_id, "p_after": after, "p_limit": 2000, **filters}
        rows = (await asyncio.to_thread(lambda: bulk_orders._sb().rpc("leadx_export_leads", args).execute())).data or []
        ids = [str(r["id"]) for r in rows if r.get("id")]
        facts = await asyncio.to_thread(_details, tenant_id, ids) if ids else {}
        addresses = [r.get("email_guess_unverified") for r in rows] + [e for f in facts.values() for e in f.get("emails") or []]
        opted = await asyncio.to_thread(opted_out_emails, addresses)
        for r in rows:
            if str(r.get("email_guess_unverified") or "").lower() in opted:
                r["email_guess_unverified"] = None
        out = io.StringIO()
        writer = csv.writer(out)
        for r in rows:
            full = _complete(r, facts.get(str(r.get("id")), {}), opted)
            if layout != "instantly" or full.get("email"):  # an email tool cannot take a lead without one
                writer.writerow(_cell(full.get(key)) for _, key in columns)
        yield out.getvalue()
        if len(rows) < 2000:
            return
        after = rows[-1]["id"]


@router.post("/{tenant_id}/dont-send")
async def dont_send(tenant_id: UUID, body: DontSend, ctx: TenantContext = Depends(require_writer)):
    """The customer's own customers: never delivered or contacted for this workspace."""
    assert_tenant_match(ctx, tenant_id)
    from app.integrations.prod.suppression import upload_suppression_rows
    rows = []
    for line in (x.strip()[:300] for x in body.lines):
        if "@" in line:
            rows.append({"email": line})
        elif sum(c.isdigit() for c in line) >= 7 and not re.search(r"[A-Za-z]", line):
            rows.append({"phone": line})
        elif "." in line and " " not in line:
            rows.append({"website": line})
    if not rows:
        raise HTTPException(422, "Give phone numbers, email addresses or websites, one per line.")
    got = await upload_suppression_rows(str(tenant_id), rows)
    return {"added": got["inserted"], "skipped": len(body.lines) - len(rows)}


@router.get("/{tenant_id}/deliveries")
def deliveries(tenant_id: UUID, ctx: TenantContext = Depends(require_admin)):
    """Where new leads are sent, and the sends that failed lately."""
    assert_tenant_match(ctx, tenant_id)
    from app.integrations.prod.outbound_sync import connected_push_providers
    failed = bulk_orders._sb().table("integration_deliveries").select("assignment_id,provider,error,attempt,created_at") \
        .eq("tenant_id", str(tenant_id)).eq("status", "failed").order("created_at", desc=True).limit(50).execute().data or []
    return {"connected": connected_push_providers(str(tenant_id)), "failed": failed}


@router.get("/{tenant_id}/leads-export.csv")
def export(tenant_id: UUID, order_id: Optional[UUID] = None, stage: Optional[str] = None, tier: Optional[str] = None,
           layout: Literal["full", "hubspot", "instantly", "calls", "letters"] = "full", ctx: TenantContext = Depends(require_admin)):
    """Every matching lead, streamed 2,000 rows at a time, with no upper limit."""
    assert_tenant_match(ctx, tenant_id)

    async def rows() -> AsyncIterator[str]:
        yield "\ufeff"  # tells Excel the file is UTF-8, so names with accents open correctly
        async for part in _csv(str(tenant_id), layout, p_order_id=str(order_id) if order_id else None, p_stage=stage or None, p_tier=tier or None):
            yield part

    return StreamingResponse(rows(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="leads.csv"'})
