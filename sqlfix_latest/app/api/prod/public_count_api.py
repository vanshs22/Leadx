"""Free public tool: how many businesses of a kind are open in a place. Numbers only, never names."""
from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.api.prod.bulk_orders_api import _slow
from app.middleware.rate_limit import check_rate_limit_async, client_ip

router = APIRouter(prefix="/public", tags=["public"])


@router.get("/count")
async def count(request: Request, vertical: str = Query(min_length=2, max_length=80), country: str = Query(pattern=r"^[A-Z]{2}$"),
                region: str = Query("", max_length=10, pattern=r"^[A-Za-z0-9]*$"), city: str = Query("", max_length=80)):
    from app.integrations.prod.open_data import count_country
    await check_rate_limit_async(client_ip(request), "public_count", 120, 3600)  # the page asks again every 1.5 seconds while it waits
    # A new count reads a whole country, and only two can run at once. Visitors share a small budget and never start one next to
    # another, so a place is always left for customers.
    found = await _slow("bulk_count", "public", count_country, vertical, country, region, city, per_hour=10, only_when_idle=True)
    return {"status": "counting"} if found is None else {"status": "ready", **found}
