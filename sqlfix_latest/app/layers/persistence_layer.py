"""PERSISTENCE LAYER.

All database writes for discovery/enrichment/scoring pass through this module.
Changing Supabase schema or adding another persistence backend should therefore
not require changes to provider implementations.
"""
from __future__ import annotations
from app.services.aio import aexec, to_async
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional
from app.memory.supabase_client import get_supabase
logger = logging.getLogger("lead_engine.layers.persistence")

def _fill_geo_fields(lead: dict) -> dict:
    import re
    state=(lead.get("state") or "").strip(); city=(lead.get("city") or "").strip(); address=(lead.get("address") or "").strip()
    if not state:
        m=re.search(r",\s*([A-Z]{2})\s*\d{0,5}\s*$",address)
        if m: lead["state"]=m.group(1)
        elif re.search(r"\b([A-Z]{2})\b\s*$",city):
            m2=re.search(r"^(.*?)\s+([A-Z]{2})$",city)
            if m2: lead["city"]=m2.group(1).strip(); lead["state"]=m2.group(2)
    return lead

# A website on one of these says nothing about which business it is.
_SHARED_HOSTS = ("facebook.com", "instagram.com", "linkedin.com", "yelp.com", "google.com", "linktr.ee", "business.site", "wixsite.com",
                 "yellowpages.com", "justdial.com", "tripadvisor.com")


def _status(value) -> Optional[str]:
    v = str(value or "").strip().upper()
    if not v:
        return None
    if "CLOSED" in v:
        return "TEMPORARILY_CLOSED" if "TEMP" in v else "CLOSED"
    return v if v in ("OPERATIONAL", "UNKNOWN") else "UNKNOWN"


def _plain(value) -> str:
    return "".join(c for c in str(value or "").lower() if c.isalnum())


def _same_business(row: dict, new: dict) -> Optional[int]:
    """How sure it is that two records are one business: the lower the number, the surer. None when they are not."""
    a, b = row.get("google_place_id"), new.get("google_place_id")
    if a and b:
        return 1 if a == b else None  # two places are two businesses, whatever else they share
    if row.get("fingerprint") and row.get("fingerprint") == new.get("fingerprint"):
        return 2
    name_a, name_b = _plain(row.get("name")), _plain(new.get("name"))
    city = bool(_plain(row.get("city"))) and _plain(row.get("city")) == _plain(new.get("city"))
    if row.get("phone_normalized") and row.get("phone_normalized") == new.get("phone_normalized"):
        # chains answer one central number at every branch, so a phone alone is not enough
        if (name_a and name_b and (name_a in name_b or name_b in name_a)) or (_plain(row.get("address")) and _plain(row.get("address")) == _plain(new.get("address"))):
            return 3
    domain = str(row.get("website_domain") or "").lower()
    if city and domain and domain == str(new.get("website_domain") or "").lower() and not domain.endswith(_SHARED_HOSTS):
        return 4
    if city and name_a == name_b and name_a and _plain(row.get("state")) and _plain(row.get("state")) == _plain(new.get("state")):
        return 5
    return None


def _merged(old: dict, new: dict) -> dict:
    """The stored record with its gaps filled. Nothing known is overwritten and a closed business stays closed."""
    out = {k: (old.get(k) if old.get(k) not in (None, "", 0, {}, []) else v) for k, v in new.items()}
    out["fingerprint"] = old.get("fingerprint") or new["fingerprint"]
    out["business_status"] = "CLOSED" if old.get("business_status") == "CLOSED" else new.get("business_status") or old.get("business_status")
    for k in ("google_rating", "review_count", "last_discovered_at", "updated_at"):
        out[k] = new.get(k) or old.get(k)
    raw = out["raw_data"] = {**(new.get("raw_data") or {}), **(old.get("raw_data") or {})}
    if raw.get("removed_people") and raw.get("owner_title_of"):
        from app.integrations.prod.suppression import name_key
        if name_key(raw["owner_title_of"]) in raw["removed_people"]:  # asked to be removed: a new read must not bring them back
            out["raw_data"] = {k: v for k, v in raw.items() if k not in ("owner_title", "owner_title_of")}
    out["source_provenance"] = {**(new.get("source_provenance") or {}), **(old.get("source_provenance") or {})}
    return out


def _resolve(pool: list[dict], payload: dict) -> dict:
    """The row this record belongs to in ``pool`` (merged into it), or the record itself added as a new row."""
    ranked = [(rank, i) for i, row in enumerate(pool) if (rank := _same_business(row, payload)) is not None]
    found = pool[min(ranked)[1]] if ranked else None
    row = _merged(found, payload) if found else {**payload}
    row["business_status"] = row.get("business_status") or "OPERATIONAL"  # the column requires a value
    phone = row.get("phone_normalized")
    if phone and any(other is not found and other.get("phone_normalized") == phone for other in pool):
        row["phone_normalized"] = None  # a number another business holds: kept only as phone_e164
    if found:
        found.update(row)
        return found
    pool.append(row)
    return row


def _candidates(sb, payloads: list[dict]) -> list[dict]:
    """Stored rows that could be one of these records."""
    rows: dict = {}
    for field in ("google_place_id", "fingerprint", "phone_normalized", "website_domain"):
        values = sorted({p[field] for p in payloads if p.get(field)})
        for i in range(0, len(values), 100):
            for r in sb.table("leads_global").select("*").in_(field, values[i:i + 100]).execute().data or []:
                rows[r["id"]] = dict(r)
    return list(rows.values())


def _with_country(lead: dict) -> dict:
    """Saved leads are offered to later orders by country; an international number says which one it is."""
    raw = dict(lead.get("raw_data") or {})
    phone = str(lead.get("phone_e164") or lead.get("phone_normalized") or "")
    if not raw.get("country") and phone.startswith("+"):
        import phonenumbers
        try:
            region = phonenumbers.region_code_for_number(phonenumbers.parse(phone))
        except phonenumbers.NumberParseException:
            region = None
        if region:
            raw["country"] = region
    return raw


def _global_payload(lead: dict, *, discovered: bool = False) -> dict:
    lead=_fill_geo_fields(lead); now=datetime.now(timezone.utc).isoformat()
    return {"fingerprint":lead.get("fingerprint"),"phone_normalized":lead.get("phone_normalized"),"phone_e164":lead.get("phone_e164"),"name":lead.get("name") or lead.get("company_name") or "","name_normalized":(lead.get("name") or lead.get("company_name") or "").lower().strip(),"address":lead.get("address"),"city":lead.get("city"),"state":lead.get("state"),"website":lead.get("website"),"website_domain":lead.get("website_domain"),"category":lead.get("category") or lead.get("industry"),"business_status":_status(lead.get("business_status")),"google_rating":lead.get("google_rating"),"review_count":lead.get("review_count") or 0,"google_place_id":lead.get("google_place_id"),"source":lead.get("source","google_maps_serper"),"raw_data":_with_country(lead),"source_provenance":{src:{"url":lead.get("source_url"),"first_seen_at":now} for src in (lead.get("sources_hit") or [lead.get("source") or "unknown"])},"last_discovered_at":now if discovered else lead.get("last_discovered_at"),"updated_at":now}

@to_async
def upsert_global(lead: dict) -> Optional[str]:
    sb=get_supabase(); payload=_global_payload(lead,discovered=True)
    try:
        pool=_candidates(sb,[payload])
        name_norm=payload["name_normalized"]
        if name_norm and payload.get("city") and payload.get("state"):
            seen={r["id"] for r in pool}
            pool+=[r for r in sb.table("leads_global").select("*").eq("name_normalized",name_norm).eq("city",payload["city"]).eq("state",payload["state"]).limit(5).execute().data or [] if r["id"] not in seen]
        row=_resolve(pool,payload)
        if row.get("id"):
            sb.table("leads_global").update({k:row.get(k) for k in payload}).eq("id",row["id"]).execute(); return row["id"]
        r=sb.table("leads_global").insert(row).execute(); return r.data[0]["id"] if r.data else None
    except Exception as e: logger.warning("upsert_global failed: %s",e); return None

async def upsert_global_batch(leads:list[dict])->list[dict]:
    """Persist fingerprinted leads through the idempotent global batch seam."""
    if not leads:
        return []
    batchable = [lead for lead in leads if lead.get("fingerprint")]
    non_batchable = [lead for lead in leads if not lead.get("fingerprint")]
    sb = get_supabase()
    if batchable:
        try:
            payloads = [_global_payload(x, discovered=True) for x in batchable]
            pool = await to_async(_candidates)(sb, payloads)
            targets = [_resolve(pool, p) for p in payloads]
            # One command cannot touch the same conflict key twice, so send one row per fingerprint.
            unique = {t["fingerprint"]: {k: t.get(k) for k in payloads[0]} for t in targets}
            rows=(await aexec(sb.table("leads_global").upsert(list(unique.values()),on_conflict="fingerprint"))).data or []
            by={r.get("fingerprint"):r.get("id") for r in rows if r.get("fingerprint")}
            for x, target in zip(batchable, targets):
                x["fingerprint"] = target["fingerprint"]
                if target["fingerprint"] in by:
                    x["id"]=by[target["fingerprint"]]
        except Exception as exc:
            logger.warning("global batch unavailable; falling back to row upserts: %s", type(exc).__name__)
            for x in batchable:
                if not x.get("id"):
                    x["id"]=await upsert_global(x)
    # A missing fingerprint has no safe ON CONFLICT key. Preserve the existing
    # identity checks per row instead of creating a duplicate-prone bulk insert.
    for x in non_batchable:
        if not x.get("id"):
            x["id"]=await upsert_global(x)
    return leads

@to_async
def prepare_enrichment_pool(leads:list[dict],reuse_days:int=14):
    if not leads:return [],[]
    try:
        from app.integrations.prod.entity_resolution import resolve_entities
        leads=resolve_entities(leads)
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
    unique=[];seen=set()
    for lead in leads:
        key=str(lead.get("fingerprint") or "") or f"{str(lead.get('name') or lead.get('company_name') or '').strip().lower()}|{str(lead.get('website_domain') or '').strip().lower()}|{str(lead.get('phone_normalized') or lead.get('phone_e164') or '').strip()}"
        if key in seen:continue
        seen.add(key);unique.append(lead)
    ids=[str(x.get("id")) for x in unique if x.get("id")]; existing={}
    if ids:
        try:
            sb=get_supabase()
            rows=[]
            for i in range(0,len(ids),500):rows += sb.table("enrichment").select("*").in_("lead_id",ids[i:i+500]).execute().data or []
            existing={str(r.get("lead_id")):r for r in rows if r.get("lead_id")}
        except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
    cutoff=datetime.now(timezone.utc)-timedelta(days=max(1,int(reuse_days)));ready=[];needs=[]
    fields=("email","email_valid","emails","phone_from_web","has_booking","booking_platform","services","social_links","owner_name","decision_makers","pitch_line","intent_score","why_now","markdown_summary","raw_extraction","enrichment_method","enrichment_ok")
    for lead in unique:
        row=existing.get(str(lead.get("id")));fresh=False
        if row and row.get("enrichment_ok"):
            try:fresh=bool(row.get("extracted_at")) and datetime.fromisoformat(str(row["extracted_at"]).replace("Z","+00:00"))>=cutoff
            except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
        if fresh:
            for k in fields:
                if row.get(k) not in (None,"",[],{}):lead[k]=row[k]
            lead["_enrichment_reused"]=True;ready.append(lead)
        else:lead["_enrichment_reused"]=False;needs.append(lead)
    return ready+needs,needs

def _save_signals(items: list[tuple[str, dict]]) -> None:
    from app.integrations.prod.buying_signals import rows_for_db
    rows = [r for lead_id, lead in items for r in rows_for_db(lead_id, lead)]
    if not rows:
        return
    try:
        get_supabase().table("lead_signals").upsert(rows, on_conflict="lead_id,signal_type,source,observed_at").execute()
    except Exception as exc:
        logger.warning("buying signals not saved: %s", type(exc).__name__)


@to_async
def save_email_verdict(lead_id: str, email: str | None, valid: bool) -> None:
    """Store what the delivery check decided, so the CRM and sequences never use an address proven dead."""
    sb = get_supabase()
    sb.table("enrichment").update({"email": email, "email_valid": valid}).eq("lead_id", lead_id).execute()
    sb.table("leads_global").update({"email": email}).eq("id", lead_id).execute()


@to_async
def upsert_enrichment(lead_id:str,lead:dict)->None:
    sb=get_supabase()
    from app.integrations.prod.suppression import drop_removed
    from app.integrations.prod.utils import normalize_email
    try:
        drop_removed([(lead_id, lead)], sb)
    except Exception as e:  # not saved: it could bring back someone who asked to be removed
        logger.warning("upsert_enrichment skipped, removal list unreadable: %s", type(e).__name__)
        return
    email = normalize_email(lead.get("email"))
    emails = [e for e in (normalize_email(value) for value in (lead.get("emails") or [])) if e]
    payload={"lead_id":lead_id,"email":email,"email_valid":bool(email) and lead.get("email_valid") is not False,"emails":emails,"phone_from_web":lead.get("phone_from_web"),"has_booking":bool(lead.get("has_booking") or lead.get("booking_platform")),"booking_platform":lead.get("booking_platform"),"services":lead.get("services") or [],"social_links":lead.get("social_links") or {},"owner_name":lead.get("owner_name") or lead.get("decision_maker_name"),"decision_makers":lead.get("decision_makers") or [],"pitch_line":lead.get("pitch_line"),"intent_score":int(lead.get("intent_score") or 0),"why_now":[str(x) for x in lead.get("why_now") or []],"markdown_summary":(lead.get("markdown_summary") or "")[:4000] or None,"raw_extraction":lead.get("raw_extraction") or {},"enrichment_method":lead.get("enrichment_method"),"enrichment_ok":bool(lead.get("enrichment_ok")),"error":lead.get("enrichment_error"),"extracted_at":datetime.now(timezone.utc).isoformat()}
    try:
        sb.table("enrichment").upsert(payload,on_conflict="lead_id").execute()
        # Keep the CRM-facing global projection from retaining a URL as email.
        update = {"email": email}
        if email:
            # Persist the verdict the pipeline already computed. It lived only in memory and in a side table, so every row in
            # leads_global read email_status='unknown' and any later check (send time, re-use by another tenant) saw nothing.
            from app.integrations.prod.contact_state import email_reason
            reason = email_reason({**lead, "email": email})
            update["email_status"] = {"valid": "valid", "probable": "probable", "invalid": "invalid", "disposable": "disposable"}.get(reason, "unknown")
            update["email_verified_at"] = datetime.now(timezone.utc).isoformat()
        sb.table("leads_global").update(update).eq("id", str(lead_id)).execute()
        _save_signals([(lead_id, lead)])
        from app.integrations.prod.evidence_graph import record_field_evidence
        record_field_evidence(lead_id, {k:v for k,v in payload.items() if k != "lead_id"}, source=payload.get("enrichment_method") or "enrichment", confidence=0.7)
    except Exception:
        for k in ("pitch_line","intent_score","why_now"):payload.pop(k,None)
        try:sb.table("enrichment").upsert(payload,on_conflict="lead_id").execute()
        except Exception as e:logger.warning("upsert_enrichment failed: %s",e)

@to_async
def upsert_score(lead_id:str,score:int,tier:str,reasoning:str,lead:Optional[dict]=None)->None:
    sb=get_supabase();lead=lead or {};row={"lead_id":lead_id,"deterministic_score":score,"total_score":score,"tier":tier,"reasoning":reasoning,"scored_at":datetime.now(timezone.utc).isoformat()}
    # Intelligence sub-scores are persisted in lead_opportunities (record_opportunity);
    # public.scores only has the canonical columns, and writing others failed every upsert.
    try:
        sb.table("scores").upsert(row,on_conflict="lead_id").execute()
        from app.integrations.prod.evidence_graph import record_field_evidence
        record_field_evidence(lead_id, {"deterministic_score":score,"total_score":score,"tier":tier,"reasoning":reasoning, **{k:row[k] for k in row if k.endswith("_score")}}, source="scoring", confidence=0.9, metadata={"tier":tier})
    except Exception:
        row.pop("pitch_line",None);row.pop("intent_score",None)
        try:sb.table("scores").upsert(row,on_conflict="lead_id").execute()
        except Exception as e:logger.warning("upsert_score failed: %s",e)

async def upsert_enrichment_batch(items: list[tuple[str, dict]]) -> list[dict]:
    """Upsert enrichment rows in one idempotent lead-keyed boundary.

    Evidence remains per-field and is projected only after the durable
    enrichment upsert.  If the batch boundary is unavailable, each row uses
    the existing single-row path rather than partially guessing at success.
    """
    if not items:
        return []
    from app.integrations.prod.suppression import drop_removed
    from app.integrations.prod.utils import normalize_email
    try:
        await to_async(drop_removed)(items, get_supabase())
    except Exception as exc:  # not saved: it could bring back someone who asked to be removed
        logger.warning("enrichment batch skipped, removal list unreadable: %s", type(exc).__name__)
        return [{"lead_id": str(lead_id), "ok": False} for lead_id, _ in items]

    payloads: list[dict] = []
    for lead_id, lead in items:
        email = normalize_email(lead.get("email"))
        emails = [e for e in (normalize_email(value) for value in (lead.get("emails") or [])) if e]
        payloads.append({
            "lead_id": str(lead_id), "email": email,
            "email_valid": bool(email) and lead.get("email_valid") is not False,
            "emails": emails, "phone_from_web": lead.get("phone_from_web"),
            "has_booking": bool(lead.get("has_booking") or lead.get("booking_platform")),
            "booking_platform": lead.get("booking_platform"), "services": lead.get("services") or [],
            "social_links": lead.get("social_links") or {},
            "owner_name": lead.get("owner_name") or lead.get("decision_maker_name"),
            "decision_makers": lead.get("decision_makers") or [],
            "pitch_line": lead.get("pitch_line"), "intent_score": int(lead.get("intent_score") or 0),
            "why_now": [str(x) for x in lead.get("why_now") or []],
            "markdown_summary": (lead.get("markdown_summary") or "")[:4000] or None,
            "raw_extraction": lead.get("raw_extraction") or {},
            "enrichment_method": lead.get("enrichment_method"),
            "enrichment_ok": bool(lead.get("enrichment_ok")),
            "error": lead.get("enrichment_error"),
            "extracted_at": datetime.now(timezone.utc).isoformat(),
        })
    try:
        sb = get_supabase()
        await aexec(sb.table("enrichment").upsert(payloads, on_conflict="lead_id"))
    except Exception as exc:
        logger.warning("enrichment batch unavailable; falling back to row writes: %s", type(exc).__name__)
        results = []
        for lead_id, lead in items:
            try:
                await upsert_enrichment(str(lead_id), lead)
                results.append({"lead_id": str(lead_id), "ok": True, "fallback": True})
            except Exception as row_exc:
                logger.warning("enrichment fallback failed: %s", type(row_exc).__name__)
                results.append({"lead_id": str(lead_id), "ok": False, "fallback": True})
        return results

    await to_async(_save_signals)(items)
    # The lead-keyed upsert above is the idempotent authority.  Additive
    # projections may fail independently without replaying the durable batch.
    from app.integrations.prod.contact_state import email_reason
    sb = get_supabase()
    updates = []
    for payload, (_lead_id, lead) in zip(payloads, items):
        if payload["email"]:  # with the verdict the pipeline computed, as the single-row save does
            reason = email_reason({**lead, "email": payload["email"]})
            updates.append(sb.table("leads_global").update({
                "email": payload["email"], "email_verified_at": datetime.now(timezone.utc).isoformat(),
                "email_status": reason if reason in ("valid", "probable", "invalid", "disposable") else "unknown",
            }).eq("id", payload["lead_id"]))
    blank = [p["lead_id"] for p in payloads if not p["email"]]
    if blank:
        updates.append(sb.table("leads_global").update({"email": None}).in_("id", blank))
    for update in updates:
        try:
            await aexec(update)
        except Exception as exc:
            logger.debug("global enrichment projection skipped: %s", type(exc).__name__)
    try:
        from app.integrations.prod.evidence_graph import record_leads_evidence
        await to_async(record_leads_evidence)(
            [(p["lead_id"], {k: v for k, v in p.items() if k != "lead_id"}, p.get("enrichment_method") or "enrichment") for p in payloads],
            confidence=0.7)
    except Exception as exc:
        logger.debug("enrichment evidence projection skipped: %s", type(exc).__name__)
    return [{"lead_id": p["lead_id"], "ok": True} for p in payloads]


async def upsert_score_batch(items: list[tuple[str, int, str, str, Optional[dict]]]) -> list[dict]:
    """Upsert score rows by lead key, retaining per-row fallback semantics."""
    if not items:
        return []
    payloads: list[dict] = []
    for lead_id, score, tier, reasoning, lead in items:
        lead = lead or {}
        row = {
            "lead_id": str(lead_id), "deterministic_score": int(score), "total_score": int(score),
            "tier": tier, "reasoning": reasoning,
            "scored_at": datetime.now(timezone.utc).isoformat(),
        }
        payloads.append(row)
    try:
        await aexec(get_supabase().table("scores").upsert(payloads, on_conflict="lead_id"))
        return [{"lead_id": row["lead_id"], "ok": True} for row in payloads]
    except Exception as exc:
        logger.warning("score batch unavailable; falling back to row writes: %s", type(exc).__name__)
        results = []
        for lead_id, score, tier, reasoning, lead in items:
            try:
                await upsert_score(str(lead_id), int(score), tier, reasoning, lead)
                results.append({"lead_id": str(lead_id), "ok": True, "fallback": True})
            except Exception as row_exc:
                logger.warning("score fallback failed: %s", type(row_exc).__name__)
                results.append({"lead_id": str(lead_id), "ok": False, "fallback": True})
        return results


async def persist_enrichment_and_score_batch(items: list[tuple[str, int, str, str, dict]]) -> dict:
    """Persist compatible enrichment and score rows, with explicit outcomes."""
    if not items:
        return {"enrichment": [], "scores": [], "ok": True}
    enrichment = await upsert_enrichment_batch([(lead_id, lead) for lead_id, _score, _tier, _reasoning, lead in items])
    scores = await upsert_score_batch(items)
    return {
        "enrichment": enrichment,
        "scores": scores,
        "ok": all(row.get("ok") for row in (*enrichment, *scores)),
    }


@to_async
def record_enrich_failure(lead_id:Optional[str],website:str,error:str)->None:
    try:get_supabase().table("enrichment_failures").insert({"lead_id":lead_id,"website":website,"error":str(error)[:500],"attempts":1,"last_attempt":datetime.now(timezone.utc).isoformat(),"resolved":False}).execute()
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)

@to_async
def record_evidence(lead_id: str, evidence: list[dict]) -> None:
    """Persist additive research evidence when the optional evidence table exists."""
    if not lead_id or not evidence:
        return
    rows=[]
    for item in evidence[:100]:
        rows.append({
            "lead_id": lead_id,
            "field_name": item.get("field") or item.get("field_name"),
            "value_json": item.get("value") if isinstance(item.get("value"), dict) else {"value": item.get("value")},
            "source": item.get("source") or "research",
            "source_url": item.get("url") or item.get("source_url"),
            "confidence": item.get("confidence"),
            "metadata": item.get("metadata") or {},
        })
    try:
        get_supabase().table("lead_evidence").insert(rows).execute()
    except Exception as exc:
        logger.debug("evidence persistence skipped: %s", exc)


# Durable Task-8 stage contract.  The run board remains the compatibility
# projection, while these fields make ordering and outcomes replay-safe.
STAGE_ORDER = ("verification", "scoring", "gating", "assignment", "crm", "delivery")
STAGE_STATUSES = {"accepted", "rejected", "retryable", "skipped", "terminal"}


def stage_transition_key(run_id: str, lead_id: str, stage: str) -> str:
    """Return the stable operation identity for one lead/run stage."""
    return f"{str(run_id)}:{str(lead_id)}:{str(stage).strip().lower()}"


# The run board (pipeline_run_leads.stage) is also written with the operator-board vocabulary
# (discovered/enriched/gated/assigned) by _board_upsert/_reconcile_run_board. Without this mapping the
# next durable transition saw "discovered" as an unknown stage and rejected every assignment.
BOARD_STAGE_ALIASES = {"discovered": "verification", "enriched": "scoring", "gated": "gating", "assigned": "assignment"}


def validate_stage_transition(current_stage: str | None, next_stage: str) -> dict:
    """Validate the only legal forward stage order without touching storage."""
    current = str(current_stage or "").strip().lower() or None
    target = str(next_stage or "").strip().lower()
    current = BOARD_STAGE_ALIASES.get(current, current) if current else None
    target = BOARD_STAGE_ALIASES.get(target, target)
    if target not in STAGE_ORDER:
        return {"ok": False, "reason": "unknown_stage", "from": current, "to": target}
    if current is None:
        return {"ok": True, "reason": "initial_stage", "from": None, "to": target}
    if current not in STAGE_ORDER:
        return {"ok": False, "reason": "unknown_current_stage", "from": current, "to": target}
    if STAGE_ORDER.index(target) < STAGE_ORDER.index(current):
        return {"ok": False, "reason": "stage_regression", "from": current, "to": target}
    return {"ok": True, "reason": "same_stage" if current == target else "forward", "from": current, "to": target}


_STAGE_STATE: "dict[tuple[str, str], dict]" = {}   # last stage written per (run, lead) by this process, so most transitions need no read
_HISTORY: list = []
_HISTORY_LOCK = __import__("threading").Lock()
_HISTORY_THREAD = None


def _flush_history() -> None:
    """Insert buffered lead_state_history rows in one request. Additive audit data: a failure is logged, never raised."""
    with _HISTORY_LOCK:
        rows, _HISTORY[:] = list(_HISTORY), []
    if not rows:
        return
    try:
        get_supabase().table("lead_state_history").insert(rows).execute()
    except Exception as exc:
        logger.debug("stage history projection unavailable: %s", type(exc).__name__)


def flush_stage_history() -> None:
    _flush_history()


def _queue_history(row: dict) -> None:
    global _HISTORY_THREAD
    with _HISTORY_LOCK:
        _HISTORY.append(row)
        big = len(_HISTORY) >= 100
    if big:
        _flush_history()
    elif _HISTORY_THREAD is None or not _HISTORY_THREAD.is_alive():
        import threading, time as _t

        def _loop():
            while True:
                _t.sleep(0.5)
                _flush_history()
        _HISTORY_THREAD = threading.Thread(target=_loop, name="leadx-stage-history", daemon=True)
        _HISTORY_THREAD.start()


@to_async
def record_stage_transition(
    tenant_id: str,
    run_id: str,
    lead_id: str,
    stage: str,
    status: str = "accepted",
    *,
    reason: str | None = None,
    metadata: Optional[dict] = None,
    assignment_id: str | None = None,
    supabase=None,
    extra: Optional[dict] = None,
    assume_new: bool = False,
    fast: bool = False,
) -> dict:
    """Persist one ordered, tenant-scoped lead stage transition.

    ``pipeline_run_leads`` is deliberately the first write.  A duplicate key
    returns the prior outcome and does not append another history event, so a
    retry cannot advance counters or bill twice.

    ``extra`` carries the display columns of the run-board card so the card and the transition are one write.
    ``fast`` (used by the streaming pipeline) reuses this process's last-written stage instead of reading it and batches history
    rows; ``assume_new`` skips the read for a lead this run has just discovered.
    """
    tenant_id, run_id, lead_id = str(tenant_id or ""), str(run_id or ""), str(lead_id or "")
    stage = str(stage or "").strip().lower()
    status = str(status or "accepted").strip().lower()
    if not tenant_id or not run_id or not lead_id:
        return {"ok": False, "reason": "missing_stage_identity"}
    if status not in STAGE_STATUSES:
        return {"ok": False, "reason": "invalid_stage_status", "status": status}
    key = stage_transition_key(run_id, lead_id, stage)
    sb = supabase or get_supabase()
    try:
        current = _STAGE_STATE.get((run_id, lead_id)) if fast else None
        if current is None and not (fast and assume_new):
            current_rows = (sb.table("pipeline_run_leads")
                            .select("stage,stage_status,stage_reason,stage_idempotency_key,tenant_id")
                            .eq("run_id", run_id).eq("lead_id", lead_id).limit(1).execute().data or [])
            current = current_rows[0] if current_rows else None
        if current and current.get("tenant_id") not in (None, tenant_id):
            return {"ok": False, "reason": "tenant_scope_denied"}
        if current and current.get("stage_idempotency_key") == key:
            return {"ok": True, "replayed": True, "stage": current.get("stage"), "status": current.get("stage_status") or status, "idempotency_key": key}
        check = validate_stage_transition(current.get("stage") if current else None, stage)
        if not check["ok"]:
            return {"ok": False, **check, "idempotency_key": key}
        if current and check["reason"] == "same_stage":
            prior_status = str(current.get("stage_status") or "accepted")
            if prior_status == status and not reason:
                return {"ok": True, "replayed": True, "stage": stage, "status": prior_status, "idempotency_key": key}

        now = datetime.now(timezone.utc).isoformat()
        row = {
            "run_id": run_id, "lead_id": lead_id, "tenant_id": tenant_id,
            "stage": stage, "stage_status": status, "stage_reason": (reason or None),
            "stage_idempotency_key": key, "included": status == "accepted",
            "updated_at": now,
            **(extra or {}),  # the board's own stage name wins over the durable one, as the old second write did
        }
        if assignment_id:
            row["crm_assignment_id"] = str(assignment_id)
        sb.table("pipeline_run_leads").upsert(row, on_conflict="run_id,lead_id").execute()
        if fast:
            _STAGE_STATE[(run_id, lead_id)] = {"stage": stage, "stage_status": status, "stage_reason": reason, "stage_idempotency_key": key, "tenant_id": tenant_id}
            if len(_STAGE_STATE) > 50000:
                _STAGE_STATE.clear()
        # The history table is additive and may be absent on old compatibility deployments.
        history_row = ({
            "lead_id": lead_id, "tenant_id": tenant_id,
            "from_state": current.get("stage") if current else None,
            "to_state": stage, "event": f"stage.{status}",
            "reason": (reason or None),
            "metadata": {**(metadata or {}), "run_id": run_id, "idempotency_key": key},
            "created_at": now,
        })
        if fast:
            _queue_history(history_row)
        else:
            try:
                sb.table("lead_state_history").insert(history_row).execute()
            except Exception as exc:
                logger.debug("stage history projection unavailable: %s", type(exc).__name__)
        return {"ok": True, "replayed": False, "stage": stage, "status": status, "idempotency_key": key}
    except Exception as exc:
        logger.warning("stage transition persistence failed: %s", type(exc).__name__)
        return {"ok": False, "reason": "stage_transition_unavailable", "retryable": True, "idempotency_key": key}
