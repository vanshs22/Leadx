"""
Client suppression lists + global opt-out registry.
Filter BEFORE enrichment so suppressed businesses never cost a crawl.
"""
from __future__ import annotations

from app.integrations.prod.field_extract import _FREE_MAIL
from app.services.aio import to_async
import hashlib
import logging
from typing import Optional

from app.integrations.prod.utils import fingerprint, normalize_phone, extract_domain
from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.suppression")


def _sb():
    return get_supabase()


def _ids_for_lead(name: str, phone, website, email) -> dict:
    phone_n = normalize_phone(phone)
    domain = extract_domain(website)
    fp = fingerprint(name, phone, website)
    em = (email or "").lower().strip() or None
    return {
        "fingerprint": fp,
        "phone_normalized": phone_n,
        "email": em,
        "domain": domain,
    }


async def is_blocked(
    tenant_id: str,
    *,
    name: str = "",
    phone: Optional[str] = None,
    website: Optional[str] = None,
    email: Optional[str] = None,
) -> tuple[bool, str]:
    """
    Two queries max (one global, one tenant) using in_ filters — not 8 round-trips.
    """
    ids = _ids_for_lead(name, phone, website, email)
    values = [v for v in ids.values() if v]
    if not values:
        return False, ""

    sb = _sb()

    # Global opt-out: single scan via or_ if client supports it; else one query per
    # non-null field collapsed with a local set membership check against fetched rows.
    try:
        opted = await _match_any_global(ids)
        if opted:
            return True, "opt_out"
    except Exception as e:
        logger.warning("opt-out check failed: %s", e)

    try:
        suppressed = await _match_any_suppression(tenant_id, ids)
        if suppressed:
            return True, "suppressed"
    except Exception as e:
        logger.warning("suppression check failed: %s", e)

    return False, ""


@to_async
def _match_any_global(ids: dict) -> bool:
    """1–2 queries: fetch candidates matching any identifier."""
    sb = _sb()
    # Prefer RPC if available
    try:
        r = sb.rpc("is_opted_out", {
            "p_fingerprint": ids.get("fingerprint"),
            "p_phone": ids.get("phone_normalized"),
            "p_email": ids.get("email"),
            "p_domain": ids.get("domain"),
        }).execute()
        if r.data is True or r.data == [True]:
            return True
        if isinstance(r.data, bool):
            return r.data
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)

    # Fallback: one query per populated field is still bad — batch with OR via PostgREST
    # PostgREST or=(fingerprint.eq.X,phone_normalized.eq.Y,...)
    clauses = []
    for field, val in ids.items():
        if val:
            # escape commas in values
            safe = str(val).replace(",", "")
            clauses.append(f"{field}.eq.{safe}")
    if not clauses:
        return False
    try:
        # supabase-py supports .or_()
        q = sb.table("global_opt_out").select("id").or_(",".join(clauses)).limit(1)
        rows = q.execute().data or []
        return bool(rows)
    except Exception:
        # ultimate fallback: check phone + email only (most common)
        for field in ("phone_normalized", "email", "domain", "fingerprint"):
            val = ids.get(field)
            if not val:
                continue
            rows = (
                sb.table("global_opt_out").select("id").eq(field, val).limit(1).execute().data or []
            )
            if rows:
                return True
        return False


@to_async
def _match_any_suppression(tenant_id: str, ids: dict) -> bool:
    sb = _sb()
    try:
        r = sb.rpc("is_suppressed", {
            "p_tenant_id": tenant_id,
            "p_fingerprint": ids.get("fingerprint"),
            "p_phone": ids.get("phone_normalized"),
            "p_email": ids.get("email"),
            "p_domain": ids.get("domain"),
        }).execute()
        if isinstance(r.data, bool):
            return r.data
        if r.data is True or r.data == [True]:
            return True
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)

    clauses = []
    for field, val in ids.items():
        if val:
            safe = str(val).replace(",", "")
            clauses.append(f"{field}.eq.{safe}")
    if not clauses:
        return False
    try:
        rows = (
            sb.table("suppression_list")
            .select("id")
            .eq("tenant_id", tenant_id)
            .or_(",".join(clauses))
            .limit(1)
            .execute()
            .data or []
        )
        return bool(rows)
    except Exception:
        for field in ("phone_normalized", "email", "domain", "fingerprint"):
            val = ids.get(field)
            if not val:
                continue
            rows = (
                sb.table("suppression_list")
                .select("id")
                .eq("tenant_id", tenant_id)
                .eq(field, val)
                .limit(1)
                .execute()
                .data or []
            )
            if rows:
                return True
        return False


@to_async
def filter_blocked_leads(
    tenant_id: str,
    leads: list[dict],
) -> tuple[list[dict], int, int]:
    """
    Bulk pre-enrich filter.
    Loads tenant suppression + relevant global opt-outs once, matches in memory.
    Returns (kept, suppression_hits, opt_out_hits).
    """
    if not leads:
        return [], 0, 0

    sb = _sb()
    phones, emails, domains, fps = set(), set(), set(), set()
    enriched_ids = []
    for lead in leads:
        name = lead.get("name") or lead.get("company_name") or ""
        ids = _ids_for_lead(
            name,
            lead.get("phone") or lead.get("phone_normalized"),
            lead.get("website"),
            lead.get("email"),
        )
        enriched_ids.append(ids)
        if ids["phone_normalized"]:
            phones.add(ids["phone_normalized"])
        if ids["email"]:
            emails.add(ids["email"])
        if ids["domain"]:
            domains.add(ids["domain"])
        if ids["fingerprint"]:
            fps.add(ids["fingerprint"])

    # Load matching opt-outs. The values go in the URL, so they are sent in chunks: one query with thousands of
    # values exceeds the URL limit and used to skip the opt-out check silently.
    opt_phones, opt_emails, opt_domains, opt_fps = set(), set(), set(), set()

    def _matches(column: str, values: set) -> set:
        found: set = set()
        vals = sorted(values)
        for i in range(0, len(vals), 100):
            for row in (sb.table("global_opt_out").select(column).in_(column, vals[i:i + 100]).execute().data or []):
                if row.get(column):
                    found.add(str(row[column]))
        return found
    try:
        opt_phones = _matches("phone_normalized", phones) if phones else set()
        opt_emails = {e.lower() for e in _matches("email", emails)} if emails else set()
        opt_domains = _matches("domain", domains) if domains else set()
        opt_fps = _matches("fingerprint", fps) if fps else set()
    except Exception as e:
        logger.warning("bulk opt-out load: %s", e)

    # Load tenant suppression similarly
    sup_phones, sup_emails, sup_domains, sup_fps = set(), set(), set(), set()
    try:
        base = sb.table("suppression_list").select(
            "phone_normalized, email, domain, fingerprint"
        ).eq("tenant_id", tenant_id)
        # Pull all for tenant if small, else by in_ batches
        rows = base.limit(10000).execute().data or []
        for row in rows:
            if row.get("phone_normalized"):
                sup_phones.add(row["phone_normalized"])
            if row.get("email"):
                sup_emails.add(row["email"].lower())
            if row.get("domain"):
                sup_domains.add(row["domain"])
            if row.get("fingerprint"):
                sup_fps.add(row["fingerprint"])
    except Exception as e:
        logger.warning("bulk suppression load: %s", e)

    kept = []
    opt_hits = 0
    sup_hits = 0
    for lead, ids in zip(leads, enriched_ids):
        if (
            (ids["phone_normalized"] and ids["phone_normalized"] in opt_phones)
            or (ids["email"] and ids["email"] in opt_emails)
            or (ids["domain"] and ids["domain"] in opt_domains)
            or (ids["fingerprint"] and ids["fingerprint"] in opt_fps)
        ):
            opt_hits += 1
            lead["_blocked"] = "opt_out"
            continue
        if (
            (ids["phone_normalized"] and ids["phone_normalized"] in sup_phones)
            or (ids["email"] and ids["email"] in sup_emails)
            or (ids["domain"] and ids["domain"] in sup_domains)
            or (ids["fingerprint"] and ids["fingerprint"] in sup_fps)
        ):
            sup_hits += 1
            lead["_blocked"] = "suppressed"
            continue
        kept.append(lead)

    return kept, sup_hits, opt_hits


def name_key(name) -> str:
    """A person's first and last name as a hash, so a removed person can be recognised without keeping the name."""
    from app.integrations.prod.waterfall_providers import _first_last
    text = " ".join(_first_last(name) or str(name or "").lower().split())
    return hashlib.sha256(text.encode()).hexdigest() if text else ""


def opted_out_emails(emails, sb=None) -> dict[str, str]:
    """The addresses among these that are on the global opt-out list, with the reason. Raises when the list cannot be read."""
    vals, found = sorted({str(e).strip().lower() for e in emails if e}), {}
    for i in range(0, len(vals), 100):
        for r in (sb or _sb()).table("global_opt_out").select("email,reason").in_("email", vals[i:i + 100]).execute().data or []:
            address = str(r["email"]).lower()
            if found.get(address) != "gdpr_erasure":
                found[address] = r.get("reason") or "requested"
    return found


def without_person(record: dict, names: set, emails: set) -> dict:
    """The changes that take these people (``name_key`` values and addresses) out of a business record, and nobody else."""
    def theirs(x) -> bool:
        if isinstance(x, dict):
            return name_key(x.get("name")) in names or str(x.get("email") or "").lower() in emails
        return str(x).lower() in emails

    out: dict = {k: None for k in ("owner_name", "decision_maker_name") if name_key(record.get(k)) in names}
    out |= {k: None for k in ("email", "email_guess") if str(record.get(k) or "").lower() in emails}
    for k in ("people", "emails", "decision_makers"):
        if isinstance(record.get(k), list) and any(map(theirs, record[k])):
            out[k] = [x for x in record[k] if not theirs(x)]
    raw = record.get("raw_extraction")
    if isinstance(raw, dict):
        change = without_person(raw, names, emails)
        if "owner_name" in out and raw.get("email_guess"):  # the guess was made from this owner's name
            change["email_guess"] = None
        if change:
            out["raw_extraction"] = {k: v for k, v in {**raw, **change}.items() if v or k not in change}
    return out


def drop_removed(items: list[tuple[str, dict]], sb=None) -> None:
    """Before (lead id, record) pairs are saved: take out people who asked to be removed, and guesses that are opted out.
    Raises when that cannot be checked, so the caller does not save."""
    ids, removed = sorted({str(i) for i, _ in items}), {}
    for i in range(0, len(ids), 100):
        for r in (sb or _sb()).table("leads_global").select("id,raw_data").in_("id", ids[i:i + 100]).execute().data or []:
            removed[str(r["id"])] = set((r.get("raw_data") or {}).get("removed_people") or [])

    def addresses(record: dict) -> list:
        people = [p.get("email") for k in ("people", "decision_makers") for p in record.get(k) or [] if isinstance(p, dict)]
        return [record.get("email"), record.get("email_guess"), *(record.get("emails") or []), *people]

    raws = [x["raw_extraction"] for _, x in items if isinstance(x.get("raw_extraction"), dict)]
    opted = opted_out_emails((e for x in [*(x for _, x in items), *raws] for e in addresses(x)), sb)
    erased = {e for e, reason in opted.items() if reason == "gdpr_erasure"}
    for lead_id, record in items:
        record.update(without_person(record, removed.get(str(lead_id), set()), erased))
        raw = record.get("raw_extraction")
        if isinstance(raw, dict) and str(raw.get("email_guess") or "").lower() in opted:
            record["raw_extraction"] = {k: v for k, v in raw.items() if k != "email_guess"}


@to_async
def upload_suppression_rows(
    tenant_id: str,
    rows: list[dict],
    source: str = "upload",
) -> dict:
    sb = _sb()
    inserted = 0
    batch = []
    for r in rows:
        phone = normalize_phone(r.get("phone") or r.get("Phone") or r.get("phone_number"))
        email = (r.get("email") or r.get("Email") or "").strip().lower() or None
        website = r.get("website") or r.get("Website") or r.get("domain")
        name = r.get("company_name") or r.get("Company") or r.get("name") or ""
        domain = extract_domain(website) if website else (
            email.split("@")[-1] if email and "@" in email else None
        )
        if domain in _FREE_MAIL:  # one gmail customer must not block every gmail business
            domain = None
        fp = fingerprint(name, phone, website)
        batch.append({
            "tenant_id": tenant_id,
            "fingerprint": fp,
            "phone_normalized": phone,
            "email": email,
            "domain": domain,
            "company_name": name or None,
            "source": source,
        })
        if len(batch) >= 100:
            sb.table("suppression_list").insert(batch).execute()
            inserted += len(batch)
            batch = []
    if batch:
        sb.table("suppression_list").insert(batch).execute()
        inserted += len(batch)
    return {"inserted": inserted}


@to_async
def add_global_opt_out(
    *,
    name: str = "",
    phone: Optional[str] = None,
    email: Optional[str] = None,
    website: Optional[str] = None,
    reason: str = "requested",
    requested_by: str = "admin",
) -> dict:
    sb = _sb()
    phone_n = normalize_phone(phone)
    domain = extract_domain(website)
    fp = fingerprint(name, phone, website)
    row = {
        "fingerprint": fp,
        "phone_normalized": phone_n,
        "email": (email or "").lower() or None,
        "domain": domain,
        "company_name": name or None,
        "reason": reason,
        "requested_by": requested_by,
    }
    try:
        sb.table("global_opt_out").insert(row).execute()
    except Exception as e:
        # Already opted out (unique violation) is success. Anything else means the person's request was NOT stored, and returning
        # ok=True here made the unsubscribe page say "done" while they stayed mailable.
        text = str(e).lower()
        if getattr(e, "code", "") == "23505" or "duplicate key" in text or "already exists" in text:
            return {"ok": True, "duplicate": True, **{k: v for k, v in row.items() if v}}
        logger.error("global opt-out NOT stored: %s", e)
        raise
    return {"ok": True, **{k: v for k, v in row.items() if v}}
