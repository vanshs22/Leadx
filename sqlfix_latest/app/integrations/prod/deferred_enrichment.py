"""Website enrichment for leads that were delivered before it ran.

A lead that several independent sources agree on is delivered at once and its website crawl is deferred
(pipeline ``enrichment_deferred``). This job does that crawl afterwards, so the client's CRM fills in owner,
social links, extra contacts and buying signals within a minute or two instead of never.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from typing import Any

from app.integrations.prod.core_policies import field_fresh

logger = logging.getLogger("lead_engine.deferred_enrichment")

_CONTACT = ("email", "email_valid", "emails", "phone_from_web", "owner_name", "social_links", "why_now", "services", "booking_platform")
_EVIDENCE = ("_enrichment_reused", "field_observed_at", "extracted_at", "enriched_at")


# A website read for one customer is not read again for the next one within this time: the facts are saved per business, not per customer.
REUSE_DAYS = int(os.getenv("LEADX_WEBSITE_REUSE_DAYS", "30"))


def queue(tenant_id: str, run_id: str, leads: list[dict]) -> int:
    """Queue one job per 50 leads. Returns how many leads were queued."""
    from app.integrations.prod import jobs
    ids = [str(x["id"]) for x in leads if x.get("enrichment_deferred") and x.get("website") and x.get("id")]
    for n in range(0, len(ids), 50):
        jobs.submit("leads.enrich_deferred", {"tenant_id": str(tenant_id), "run_id": str(run_id), "lead_ids": ids[n:n + 50]},
                    tenant_id=str(tenant_id), idempotency_key=f"pipeline:{run_id}:enrich_deferred:{n // 50}",
                    operation_kind="leads.enrich_deferred", actor_scope=str(run_id), created_by="pipeline-post-delivery")
    return len(ids)


def _load(tenant_id: str, ids: list[str]) -> list[dict]:
    from app.memory.supabase_client import get_supabase
    sb = get_supabase()
    owned = {str(r["lead_id"]) for r in sb.table("lead_assignments").select("lead_id").eq("tenant_id", tenant_id).in_("lead_id", ids).execute().data or []}
    if not owned:
        return []
    rows = sb.table("leads_global").select("*").in_("id", sorted(owned)).execute().data or []
    saved = {str(r["lead_id"]): r for r in sb.table("enrichment").select("*").in_("lead_id", sorted(owned)).execute().data or []}
    out = []
    for row in rows:
        lead = {k: v for k, v in row.items() if k not in _EVIDENCE}
        for key in _CONTACT:
            value = (saved.get(str(row["id"])) or {}).get(key)
            if value not in (None, "", [], {}):
                lead[key] = value
        facts = saved.get(str(row["id"])) or {}
        if facts.get("enrichment_ok") and field_fresh("website", facts.get("extracted_at"), ttl_days=REUSE_DAYS):
            lead["_already_read"] = True
        out.append(lead)
    return out


SECOND_PASS_AFTER = 6 * 3600  # a site that was down or blocking is often back by then


def _later(tenant_id: str, lead_ids: list[str]) -> None:
    from app.integrations.prod import jobs
    jobs.enqueue("leads.enrich_deferred", {"tenant_id": tenant_id, "lead_ids": lead_ids, "second": True}, tenant_id=tenant_id,
                 delay_seconds=SECOND_PASS_AFTER, priority=-3, created_by="second-pass",
                 idempotency_key=f"second:{tenant_id}:{hashlib.sha1(','.join(lead_ids).encode()).hexdigest()}")


def _mark_unread(lead_ids: list[str]) -> None:
    """So the customer sees "could not read" and not an endless "still looking". An existing record is left as it is."""
    from app.memory.supabase_client import get_supabase
    try:
        get_supabase().table("enrichment").upsert([{"lead_id": i, "enrichment_ok": False, "error": "website could not be read"} for i in lead_ids],
                                                  on_conflict="lead_id", ignore_duplicates=True).execute()
    except Exception as exc:
        logger.warning("could not mark unread websites: %s", type(exc).__name__)


async def run(payload: dict[str, Any]) -> dict[str, Any]:
    from app.integrations.prod.contact_verification_mesh import verify_email
    from app.integrations.prod.linkedin_lookup import enrich_lead_linkedin, site_company
    from app.integrations.prod.waterfall_providers import email_pattern_guess
    from app.layers.enrichment_layer import enrich
    from app.layers.persistence_layer import upsert_enrichment_batch
    leads = await asyncio.to_thread(_load, str(payload["tenant_id"]), [str(x) for x in payload.get("lead_ids") or []])
    found = len(leads)
    second = bool(payload.get("second"))  # the later, slower try: unreadable sites and steps there was no time for
    if not second:
        leads = [x for x in leads if not x.get("_already_read")]
    size = max(1, int(os.getenv("LEADX_DEFERRED_ENRICH_CONCURRENCY", "8")))
    done = failed = 0
    gate, saving, ready = asyncio.Semaphore(size), asyncio.Lock(), []
    again, unread, gained = [], [], []

    async def save() -> None:
        async with saving:  # leads that finish while a save runs go together in the next one
            batch = ready[:]
            ready.clear()
            await upsert_enrichment_batch(batch)

    async def one(lead: dict) -> None:
        nonlocal done, failed
        async with gate:  # a slow website holds one place, not the whole group; a read lead is saved without waiting for the others
            before = lead.get("email")
            known = (lead.get("email"), lead.get("owner_name"))
            lead = (await enrich([dict(lead)], max_concurrent=1, use_firecrawl=second))[0]
            if not lead.get("enrichment_ok"):
                failed += 1  # keep what was delivered; a failed crawl must not blank it
                if lead.get("website"):
                    again.append(str(lead["id"]))
                    unread.append(str(lead["id"]))
                return
            if lead.get("email") and lead["email"] != before:
                verdict = (await verify_email(lead["email"], allow_paid=False)).get("canonical") or {}
                if verdict.get("status") in {"invalid", "undeliverable", "disposable", "no_mx_or_unresolved"}:
                    lead["email"] = before  # never replace a delivered address with a dead one
            if not lead.get("owner_name") or site_company(lead)[0]:
                lead = await enrich_lead_linkedin(lead)
            if not lead.get("email") and lead.get("owner_name"):  # kept apart from the email, so outreach never writes to a guess
                guess = await email_pattern_guess(lead, "email")
                if guess:
                    lead["raw_extraction"] = {**(lead.get("raw_extraction") or {}), "email_guess": guess["value"]}
            done += 1
            if (lead.get("raw_extraction") or {}).get("skipped_steps") and not (lead.get("email") and lead.get("owner_name")):
                again.append(str(lead["id"]))
            if second and ((lead.get("email") and lead["email"] != known[0]) or (lead.get("owner_name") and lead["owner_name"] != known[1])):
                gained.append(str(lead["id"]))
        ready.append((str(lead["id"]), lead))
        await save()

    await asyncio.gather(*(one(x) for x in leads))
    if unread:
        await asyncio.to_thread(_mark_unread, unread)
    if again and not second:
        await asyncio.to_thread(_later, str(payload["tenant_id"]), sorted(again))
    if gained:
        from app.integrations.prod import order_delivery
        await order_delivery.updated(str(payload["tenant_id"]), gained)
    return {"ok": True, "enriched": done, "failed": failed, "reused": found - len(leads), "skipped": len(payload.get("lead_ids") or []) - found}
