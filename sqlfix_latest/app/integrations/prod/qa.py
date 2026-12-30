"""Operator QA + accuracy stats — the trust layer ZoomInfo sells on brand."""
from __future__ import annotations

from app.services.aio import aexec, to_async
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.qa")


@to_async
def submit_qa(
    *,
    lead_id: Optional[str],
    assignment_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    phone_ok: Optional[bool] = None,
    email_ok: Optional[bool] = None,
    business_open: Optional[bool] = None,
    notes: str = "",
    reviewed_by: str = "ops",
) -> dict:
    sb = get_supabase()
    row = {
        "lead_id": lead_id,
        "assignment_id": assignment_id,
        "tenant_id": tenant_id,
        "phone_ok": phone_ok,
        "email_ok": email_ok,
        "business_open": business_open,
        "notes": notes[:1000],
        "reviewed_by": reviewed_by,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
    }
    r = sb.table("lead_qa").insert(row).execute()
    return (r.data or [row])[0]


@to_async
def accuracy_stats(tenant_id: Optional[str] = None, days: int = 30) -> dict[str, Any]:
    sb = get_supabase()
    q = sb.table("lead_qa").select("phone_ok, email_ok, business_open, reviewed_at")
    if tenant_id:
        q = q.eq("tenant_id", tenant_id)
    rows = q.order("reviewed_at", desc=True).limit(2000).execute().data or []
    # filter days in python for portability
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    recent = []
    for r in rows:
        try:
            ts = datetime.fromisoformat(str(r["reviewed_at"]).replace("Z", "+00:00"))
            if ts >= cutoff:
                recent.append(r)
        except Exception:
            recent.append(r)

    def rate(field: str) -> Optional[float]:
        vals = [r[field] for r in recent if r.get(field) is not None]
        if not vals:
            return None
        return round(100.0 * sum(1 for v in vals if v) / len(vals), 1)

    return {
        "days": days,
        "samples": len(recent),
        "phone_ok_pct": rate("phone_ok"),
        "email_ok_pct": rate("email_ok"),
        "business_open_pct": rate("business_open"),
        "tenant_id": tenant_id,
    }


@to_async
def report_bad_lead(
    tenant_id: str,
    assignment_id: str,
    reason: str,
    detail: str = "",
    lead_id: Optional[str] = None,
) -> dict:
    sb = get_supabase()
    row = {
        "tenant_id": tenant_id,
        "assignment_id": assignment_id,
        "lead_id": lead_id,
        "reason": reason,
        "detail": detail[:1000],
        "status": "open",
    }
    r = sb.table("bad_lead_reports").insert(row).execute()
    return (r.data or [row])[0]


# Needs that the home page itself can disprove. A job advert, a permit or a review is not on it, so those wait for a person.
_ON_THE_PAGE = {"no_website", "no_online_booking", "missing_page_basics"}


async def need_is_wrong(tenant_id: str, lead_id: str, kinds: tuple[str, ...] = ()) -> Optional[bool]:
    """Read the website again. True: it shows the opposite of every need we sold. False: a need is still there. None: could not check."""
    from app.integrations.prod import enricher
    from app.integrations.prod.local_signals import detect_site_gaps
    from app.integrations.prod.offers import OFFERS
    sb = get_supabase()
    lead = ((await aexec(sb.table("leads_global").select("name,city,website").eq("id", lead_id).limit(1))).data or [{}])[0]
    needs = set(kinds) or {n for _, of_offer in OFFERS.values() for n in of_offer}
    rows = (await aexec(sb.table("lead_signals").select("tenant_id,signal_type,evidence,expires_at").eq("lead_id", lead_id).limit(200))).data or []
    now = datetime.now(timezone.utc).isoformat()
    sold = [r for r in rows if r.get("signal_type") in needs and str(r.get("expires_at") or now) >= now and str(r.get("tenant_id") or tenant_id) == tenant_id]
    if not sold:
        return None
    website = lead.get("website") or await enricher._resolve_website(str(lead.get("name") or ""), lead.get("city"))
    website = enricher._normalize_website_url(website)
    page = await enricher.fetch_scrapling(website) if website and await enricher.home_allowed(website) else {}
    html = (page.get("html") or "") if page.get("ok") else ""
    facts = enricher.site_facts(html)
    if not facts:
        return None
    booking = bool(enricher._parse_content(html, website).get("has_booking"))
    still = {o.type for o in detect_site_gaps({**facts, "has_website": True, "has_booking": booking, "url": website})}
    if any(r["signal_type"] in still for r in sold):
        return False

    def disproved(r: dict) -> bool:
        if r["signal_type"] == "ads_without_capture":  # the ads can come from an ads library, so a page without a tag proves nothing
            return facts["has_contact_form"] or booking
        if r["signal_type"] == "slow_or_broken_site":  # speed is not measured here
            return (r.get("evidence") or {}).get("detail") == "not mobile friendly"
        return r["signal_type"] in _ON_THE_PAGE
    return True if all(disproved(r) for r in sold) else None


async def recheck_bad_lead(lead_id: str, kind: str) -> dict:
    """After a credit for a dead contact or a closed business: stop the shared record from being handed to the next customer.

    One customer's word is never enough on its own. It takes our own check, or a second workspace saying the same.
    """
    sb = get_supabase()
    rows = (await aexec(sb.table("leads_global").select("email,website").eq("id", lead_id).limit(1))).data or []
    if not rows:
        return {"ok": False, "error": "lead_not_found"}
    said = (await aexec(sb.table("bad_lead_reports").select("tenant_id,reason").eq("lead_id", lead_id).limit(50))).data or []
    words = {"email": ("dead_email", "email_bounce", "bounce"), "closed": ("closed", "closed_business")}[kind]
    agreed = len({r["tenant_id"] for r in said if str(r.get("reason") or "").lower() in words}) >= 2
    lead, change = rows[0], {}
    if kind == "email" and lead.get("email"):
        from app.integrations.prod.contact_verification_mesh import verify_email
        if agreed or (await verify_email(lead["email"], allow_paid=False)).get("status") == "invalid":
            change = {"email_status": "invalid"}
    elif kind == "closed":
        if not agreed and lead.get("website"):
            from app.integrations.prod import enricher
            got = await enricher.fetch_scrapling(lead["website"], timeout=15)
            agreed = not got.get("ok") and not got.get("status")  # the address no longer answers at all
        if agreed:
            change = {"business_status": "CLOSED"}
    if change:
        await aexec(sb.table("leads_global").update(change).eq("id", lead_id))
    return {"ok": True, "changed": sorted(change)}


async def _invalidate_confirmed_email(sb, report_id: str) -> None:
    """An admin-confirmed dead email is dead for every tenant, so stop the shared pool from handing it out as verified again.
    Only after admin confirmation: a single client's claim must not be able to poison a lead shared with others."""
    try:
        rep = ((await aexec(sb.table("bad_lead_reports").select("reason,lead_id").eq("id", report_id).limit(1))).data or [None])[0]
        if rep and rep.get("lead_id") and str(rep.get("reason") or "").lower() in {"dead_email", "email_bounce", "bounce"}:
            await aexec(sb.table("leads_global").update({"email_status": "invalid", "email_verified_at": datetime.now(timezone.utc).isoformat()})
                        .eq("id", rep["lead_id"]))
    except Exception as e:
        logger.warning("invalidate confirmed bad email: %s", e)


async def resolve_bad_lead(
    report_id: str,
    *,
    credit: bool = True,
    tenant_id: Optional[str] = None,
    assignment_id: Optional[str] = None,
) -> dict:
    sb = get_supabase()
    status = "credited" if credit else "rejected"
    (await aexec(sb.table("bad_lead_reports").update({
        "status": status,
        "resolved_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", report_id)))
    if credit and tenant_id and assignment_id:
        try:
            from app.integrations.prod.credits import credit_dead_contact
            await credit_dead_contact(
                tenant_id, assignment_id, "manual", {"report_id": report_id}  # "client_report" was not an accepted credit type
            )
        except Exception as e:
            logger.warning("credit on bad lead: %s", e)
    if credit:
        await _invalidate_confirmed_email(sb, report_id)
    return {"ok": True, "status": status}
