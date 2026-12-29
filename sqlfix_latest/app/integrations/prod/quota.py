"""One answer to "how many leads may this customer still get this month", for each kind of lead."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("lead_engine.quota")


def quota(sb: Any, tenant_id: str) -> dict[str, dict[str, int]]:
    """{"verified": {limit, extra, used, reserved, left}, "list": {...}, "proven": {...}} from the database function that also enforces it."""
    try:
        data = sb.rpc("leadx_quota", {"p_tenant_id": str(tenant_id)}).execute().data
        if isinstance(data, dict) and "verified" in data and "list" in data:
            return data
    except Exception as exc:
        logger.warning("leadx_quota unavailable (%s); reading the tables", type(exc).__name__)
    # Display only, for a database without migration 20261225000100: it does not know agency pools.
    period = datetime.now(timezone.utc).replace(day=1).date().isoformat()
    tenant = (sb.table("tenants").select("*").eq("id", str(tenant_id)).limit(1).execute().data or [{}])[0]
    used = (sb.table("usage_log").select("*").eq("tenant_id", str(tenant_id)).eq("period", period).limit(1).execute().data or [{}])[0]
    verified = int(tenant.get("leads_per_month_limit") or 0)
    listed = tenant.get("list_leads_per_month_limit")

    def one(limit: int, extra: str, delivered: str, reserved: str) -> dict[str, int]:
        e, u, r = (int(used.get(k) or 0) for k in (extra, delivered, reserved))
        return {"limit": limit, "extra": e, "used": u, "reserved": r, "left": max(limit + e - u - r, 0)}
    return {"verified": one(verified, "rollover_credits", "leads_delivered", "quota_reserved"),
            "list": one(verified if listed is None else int(listed), "list_extra", "list_delivered", "")}


def request_kind(sb: Any, tenant_id: str, icp_id: str | None, offer: str | None) -> str:
    """The quota that a verified search of this audience uses: "proven" when each lead must prove a need, else "verified"."""
    from app.integrations.prod.offers import required_needs
    # Without migration 20261230000100 there is no proven quota, and these leads count as verified as before.
    return "proven" if required_needs(icp_id, offer) and "proven" in quota(sb, tenant_id) else "verified"
