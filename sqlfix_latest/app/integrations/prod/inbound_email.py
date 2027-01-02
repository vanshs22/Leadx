"""
Inbound replies via SES receiving -> SNS -> this webhook. Uses "plus
addressing" for routing: outbound emails set reply_to to
replies+{tenant_id}@REPLY_DOMAIN, so an inbound reply's "To" header
carries the tenant_id directly -- no fragile cross-tenant email matching
needed. The "From" address is then matched against that tenant's leads
to find which specific lead/assignment replied.

AWS-side setup (not something this code can do for you): SES receipt
rule on REPLY_DOMAIN -> SNS topic -> HTTPS subscription pointed at
POST /webhooks/ses-inbound. This module handles the SNS subscription
handshake automatically on first message.
"""
from __future__ import annotations

from app.services.aio import aexec, offload, to_async
import email
import hashlib
import json
import html
import logging
import os
import re
from email.header import decode_header
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Optional

import httpx

from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.inbound_email")

_PLUS_TAG = re.compile(r"replies\+([a-zA-Z0-9-]+)@")

_MSGID = re.compile(r"<([^<>\s]+)>")


def referenced_ids(msg: email.message.Message) -> list[str]:
    """Message IDs this mail answers, in every form email_sends.provider_id stores: SMTP keeps <id@host>, SES only the id."""
    out: list[str] = []
    for mid in _MSGID.findall(" ".join([msg.get("In-Reply-To", ""), msg.get("References", "")]))[-40:]:
        out.append(f"<{mid}>")
        local, _, host = mid.partition("@")
        if host.lower().endswith("amazonses.com"):
            out.append(local)
    return list(dict.fromkeys(out))


_OPTOUT_PATTERNS = (
    r"\bunsubscribe\b", r"\bopt[- ]?out\b", r"\bremove me\b",
    r"\btake me off\b", r"\bstop (?:emailing|contacting|messaging|sending|mailing) me\b",
    r"\bplease stop\b", r"\b(?:do not|don['’]t) (?:e-?mail|contact|message) (?:me|us)\b",
    r"\A\s*(?:please\s+)?stop(?:\s+please)?[\s.!]*(?:\n|\Z)",  # a first line that is only STOP
)
_POSITIVE_WORDS = {
    "interested", "sounds good", "let's talk", "lets talk", "call me",
    "yes please", "tell me more", "schedule", "book a", "when can we", "sign me up",
}
_NEGATIVE_WORDS = {"not interested", "no thanks", "no thank you", "stop contacting", "not a fit"}


def _decode(s: Optional[str]) -> str:
    if not s:
        return ""
    parts = decode_header(s)
    return "".join(p.decode(enc or "utf-8", errors="ignore") if isinstance(p, bytes) else p for p, enc in parts)


def _decode_part(part: email.message.Message) -> str:
    try:
        payload = part.get_payload(decode=True)
        if payload is None:
            payload = part.get_payload()
        if isinstance(payload, bytes):
            return payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
        return str(payload or "")
    except Exception:
        return ""


def _html_to_text(html: str) -> str:
    # Keep this dependency-free; inbound classification only needs readable text.
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?is)<blockquote.*?>.*?</blockquote>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|tr)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _strip_quoted_reply(text: str) -> str:
    """Return the newest human-authored portion, excluding quoted history/signatures.

    This prevents our own outbound footer (which commonly contains "unsubscribe")
    or a quoted old positive/negative reply from changing classification.
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        low = stripped.lower()
        if stripped.startswith(">"):
            break
        if re.match(r"^on .+ wrote:$", low):
            break
        if re.match(r"^[-_ ]*original message[-_ ]*$", low):
            break
        if re.match(r"^from:\s*.+", low) and kept and len(kept) >= 1:
            break
        kept.append(line)
    result = "\n".join(kept).strip()
    # Common signature delimiter; do not allow a signature/footer to become the reply.
    result = re.split(r"\n--\s*\n", result, maxsplit=1)[0].strip()
    return result


def _extract_text(msg: email.message.Message) -> str:
    plain = []
    html = []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_maintype() == "multipart":
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disposition:
            continue
        ctype = part.get_content_type()
        value = _decode_part(part)
        if ctype == "text/plain" and value.strip():
            plain.append(value)
        elif ctype == "text/html" and value.strip():
            html.append(value)
    text = "\n".join(plain).strip() or _html_to_text("\n".join(html))
    return _strip_quoted_reply(text)


def keyword_category(body: str) -> Optional[str]:
    """Fast, free, deterministic pre-filter. Returns None if ambiguous --
    caller falls back to an LLM classification only when this can't decide,
    keeping the common/obvious cases at zero marginal cost."""
    low = body.lower()
    if any(re.search(p, low) for p in _OPTOUT_PATTERNS):
        return "opt_out"
    if any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", low) for w in _NEGATIVE_WORDS):
        return "negative"
    if any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", low) for w in _POSITIVE_WORDS):
        return "positive"
    return None


async def llm_category(body: str) -> str:
    """Cheap Haiku classification for replies the keyword filter can't
    place -- same cost-conscious pattern as the LLM scoring layer."""
    try:
        import anthropic
        client = anthropic.AsyncAnthropic()
        resp = await client.messages.create(
            model="claude-haiku-5-5",
            max_tokens=10,
            thinking={"type": "disabled"},  # one-word answer; thinking would use up the limit
            messages=[{
                "role": "user",
                "content": (
                    "Classify this email reply as exactly one word: positive, negative, "
                    f"opt_out, or question.\n\nReply:\n{body[:800]}"
                ),
            }],
        )
        text = resp.content[0].text.strip().lower()
        return text if text in ("positive", "negative", "opt_out", "question") else "unclassified"
    except Exception:
        logger.warning("LLM reply classification failed, leaving unclassified", exc_info=True)
        return "unclassified"


@to_async
def _find_assignment(tenant_id: str, from_email: str, message_ids: Optional[list[str]] = None) -> Optional[str]:
    """The thread decides first (a colleague may answer), then the sender address."""
    sb = get_supabase()
    if message_ids:
        sent = (sb.table("email_sends").select("assignment_id,created_at").eq("tenant_id", tenant_id)
                .in_("provider_id", message_ids).order("created_at", desc=True).limit(20).execute().data or [])
        for row in sent:
            if row.get("assignment_id"):
                return row["assignment_id"]
    leads = sb.table("leads_global").select("id").eq("email", from_email.strip().lower()).execute().data or []
    lead_ids = [l["id"] for l in leads]
    if not lead_ids:
        enriched = (sb.table("enrichment").select("lead_id")
                    .eq("email", from_email.strip().lower()).limit(100).execute().data or [])
        lead_ids = [r["lead_id"] for r in enriched if r.get("lead_id")]
    if not lead_ids:
        return None
    rows = (
        sb.table("lead_assignments")
        .select("id")
        .eq("tenant_id", tenant_id)
        .in_("lead_id", lead_ids)
        .limit(1)
        .execute()
        .data
    )
    return rows[0]["id"] if rows else None


@to_async
def _written_to(tenant_id: str, message_ids: list[str]) -> str:
    """The address we sent the mail this one answers to; "" when it answers nothing this workspace sent."""
    if not message_ids:
        return ""
    rows = (get_supabase().table("email_sends").select("to_email").eq("tenant_id", tenant_id)
            .in_("provider_id", message_ids).limit(1).execute().data or [])
    return str(rows[0].get("to_email") or "").strip().lower() if rows else ""


async def _copy_to_customer(tenant_id: str, from_email: str, subject: str, body: str) -> None:
    """A customer sending from their own domain gets each reply in their own inbox too. Never fails the delivery."""
    try:
        rows = (await aexec(get_supabase().table("tenant_email_settings").select("domain,reply_to,domain_verified").eq("tenant_id", tenant_id).limit(1))).data or []
        row = rows[0] if rows else {}
        to = str((row.get("domain_verified") and row.get("reply_to")) or "").strip().lower()
        reply_domain = (os.getenv("REPLY_DOMAIN") or "").strip().lower()
        if not to or to == from_email or (reply_domain and to.endswith("@" + reply_domain)):  # never mail ourselves in a loop
            return
        from app.integrations.prod import email_outreach, ses_domain
        from app.middleware.rate_limit import check_rate_limit_async
        await check_rate_limit_async(tenant_id, "reply_copy", 100, 3600)
        from_email, subject = " ".join(from_email.split()), " ".join(subject.split())  # no line breaks into headers
        send = email_outreach.send_via_resend if os.getenv("RESEND_API_KEY") else ses_domain.send_via_ses
        text = f"{from_email} replied:\n\n{body[:5000]}\n\nAnswer this mail to write to them directly."
        markup = "<p>" + html.escape(text).replace("\n", "<br>") + "</p>"
        result = await send(to, f"Reply from {from_email}: {subject}"[:200], markup, text, reply_to=from_email,
                            extra_headers={"Auto-Submitted": "auto-generated"})
        if not result.get("ok"):
            logger.warning("reply copy not sent tenant=%s: %s", tenant_id, result.get("error"))
    except Exception:
        logger.warning("reply copy not sent tenant=%s", tenant_id, exc_info=True)


def _enqueue_reply(tenant_id: str, reply: dict) -> bool:
    """Queue the reply for automations. The key is stable, so queueing it again after a failure is safe."""
    from app.integrations.prod.automation_engine import enqueue_event
    body = str(reply.get("body_text") or "")
    body_hash = hashlib.sha256(body.strip().lower().encode("utf-8")).hexdigest()
    identity = reply.get("message_id") or str(reply.get("subject") or "").strip().lower()
    fields = ("assignment_id", "from_email", "subject", "category", "body_text", "intent", "sentiment", "reply_score", "urgency", "next_action")
    try:
        enqueue_event(tenant_id, "email.reply_received", "assignment", reply.get("assignment_id"),
                      {k: reply.get(k) for k in fields}, f"reply:{tenant_id}:{identity}:{reply.get('from_email')}:{body_hash}")
        return True
    except Exception:
        logger.error("reply stored but not queued for automation tenant=%s", tenant_id, exc_info=True)
        return False


async def _handle_bounce_message(tenant_id: str, raw_mime: str, kind: dict, message_id: str, subject: str) -> dict:
    """A delivery-failure notice: record it against the address that failed. A hard bounce suppresses the address and stops its
    sequences only when the notice quotes a message this tenant really sent there: anyone can mail a fake notice to the reply address."""
    sb = get_supabase()
    failed = kind.get("failed_recipient")
    if message_id:
        seen = (await aexec(sb.table("email_bounces").select("id").eq("tenant_id", tenant_id).eq("diagnostic", f"msgid:{message_id}").limit(1))).data or []
        if seen:
            return {"ok": True, "duplicate": True, "category": "bounce"}
    from app.integrations.prod.imap_inbound import _bounce_tenant
    ours = bool(failed) and await _bounce_tenant(raw_mime, failed) == tenant_id
    hard = ours and kind["bounce_type"] == "hard"
    if failed:
        (await aexec(sb.table("email_bounces").insert({
            "tenant_id": tenant_id, "email": failed, 
            # Same words as the SES events, so the bounce rate that pauses sending counts these too. Unproven notices never count.
            "event_type": "Bounce" if ours else "unproven_bounce", "bounce_type": "Permanent" if kind["bounce_type"] == "hard" else "Transient",
            "diagnostic": f"msgid:{message_id}" if message_id else (subject or "")[:200], "suppressed": hard,
        })))
        if hard:
            from app.integrations.prod.suppression import add_global_opt_out
            await add_global_opt_out(email=failed, reason="hard_bounce", requested_by="inbound_dsn")
            from app.integrations.prod.unsubscribe import stop_sequences_for_email
            await stop_sequences_for_email(failed, status="stopped_bounce")
    return {"ok": True, "tenant_id": tenant_id, "category": "bounce", "bounce_type": kind["bounce_type"], "failed_recipient": failed}


async def handle_reply(raw_mime: str, tenant_id: Optional[str] = None) -> dict:
    """tenant_id is given by the IMAP poller; the SES path derives it from the plus-tag."""
    sb = get_supabase()
    msg = email.message_from_string(raw_mime)
    to_header = _decode(msg.get("To", ""))
    from_header = _decode(msg.get("From", ""))
    subject = _decode(msg.get("Subject", ""))
    message_id = _decode(msg.get("Message-ID", "")).strip()
    body = _extract_text(msg).strip()

    m = _PLUS_TAG.search(to_header)
    tenant_id = tenant_id or (m.group(1) if m else None)
    from_email = parseaddr(from_header)[1].strip().lower() or from_header.strip().lower()

    if not tenant_id:
        logger.warning("inbound reply with no tenant plus-tag in To: %s", to_header)
        return {"ok": False, "error": "no_tenant_tag_in_to_address"}

    # SNS can redeliver the same message under a new envelope. Message-ID is
    # the stable, provider-supplied identity; reject duplicates before any
    # reply event or sequence state transition is emitted.
    if message_id:
        duplicate = (await aexec(
            sb.table("email_replies").select("*")
            .eq("tenant_id", tenant_id).eq("message_id", message_id).limit(1)
        )).data or []
        if duplicate:
            return {"ok": await offload(_enqueue_reply, tenant_id, duplicate[0]), "duplicate": True, "tenant_id": tenant_id,
                    "assignment_id": duplicate[0].get("assignment_id"),
                    "category": duplicate[0].get("category")}

    from app.integrations.prod import inbound_classify as ic
    kind = ic.classify_inbound(msg, body)
    if kind["kind"] == ic.BOUNCE:
        return await _handle_bounce_message(tenant_id, raw_mime, kind, message_id, subject)

    assignment_id = await _find_assignment(tenant_id, from_email, referenced_ids(msg))
    if kind["kind"] == ic.AUTO_REPLY:
        # Out-of-office and other automatic mail: keep it on record, but it is not an answer. It must not stop the sequence, score as
        # intent or wake a "hot reply" automation.
        (await aexec(sb.table("email_replies").insert({
            "tenant_id": tenant_id, "assignment_id": assignment_id, "from_email": from_email, "subject": subject,
            "body_text": body[:2000], "category": "auto_reply", "message_id": message_id or None,
        })))
        back = ic.ooo_return_date(body)
        if back and assignment_id:
            # Hold the next follow-up until the day after they are back, so it is not buried under a week of unread mail.
            resume = datetime.combine(back + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).replace(hour=14).isoformat()
            try:
                (await aexec(sb.table("email_sequence_enrollments").update({"next_send_at": resume, "deferred_reason": "out_of_office"})
                             .eq("tenant_id", tenant_id).eq("assignment_id", assignment_id).eq("status", "active").lt("next_send_at", resume)))
            except Exception:
                logger.warning("out-of-office reschedule failed for %s", assignment_id, exc_info=True)
        return {"ok": True, "tenant_id": tenant_id, "assignment_id": assignment_id, "category": "auto_reply", "auto_reply": True, "ignored": "auto_reply",
                "resume_after": back.isoformat() if back else None}

    category = keyword_category(body) or await llm_category(body)
    from app.integrations.prod.reply_intelligence import score_reply
    intelligence = score_reply(body, category)

    reply = {
        "tenant_id": tenant_id,
        "assignment_id": assignment_id,
        "from_email": from_email,
        "subject": subject,
        "body_text": body[:5000],
        "category": category,
        "message_id": message_id or None,
        "intent": intelligence["intent"],
        "sentiment": intelligence["sentiment"],
        "reply_score": intelligence["reply_score"],
        "urgency": intelligence["urgency"],
        "next_action": intelligence["next_action"],
        "metadata": {"to": parseaddr(to_header)[1].strip().lower()},  # an answer goes out from the mailbox it was sent to
    }
    # Blocked before the reply is stored: if this fails, the redelivered mail runs it again instead of counting as a duplicate.
    optout_result: dict = {}
    if category == "opt_out":
        from app.integrations.prod.unsubscribe import process_unsubscribe
        optout_result = await process_unsubscribe(tenant_id, from_email) or {}
        # A colleague may answer for them: the address we wrote to must not be written to again either.
        written = await _written_to(tenant_id, referenced_ids(msg))
        if written and written != from_email:
            await process_unsubscribe(tenant_id, written)

    await aexec(sb.table("email_replies").insert(reply))

    if assignment_id:  # the reply address is public, so only mail from someone we wrote to is forwarded
        await _copy_to_customer(tenant_id, from_email, subject, body)

    # Queue event-driven automations after durable reply storage. The webhook never executes arbitrary workflow actions inline.
    queued = await offload(_enqueue_reply, tenant_id, reply)

    # A campaign may intentionally continue after a non-opt-out reply, but an
    # opt-out always wins for compliance. Non-campaign enrollments retain the
    # historical stop-on-reply behavior.
    if assignment_id:
        enrollments = (await aexec(
            sb.table("email_sequence_enrollments")
            .select("id,campaign_id,status")
            .eq("tenant_id", tenant_id).eq("assignment_id", assignment_id)
            .in_("status", ["active", "sending"])
        )).data or []
        for enrollment in enrollments:
            should_stop = category == "opt_out" or not enrollment.get("campaign_id")
            if enrollment.get("campaign_id") and category != "opt_out":
                campaign = (await aexec(
                    sb.table("autonomous_campaigns").select("stop_on_reply")
                    .eq("id", enrollment["campaign_id"]).limit(1)
                )).data or []
                should_stop = bool(campaign[0].get("stop_on_reply", True)) if campaign else True
            if should_stop:
                await aexec(
                    sb.table("email_sequence_enrollments")
                    .update({"status": "stopped_reply", "locked_at": None, "locked_by": None})
                    .eq("id", enrollment["id"])
                    .in_("status", ["active", "sending"])
                )

        if category == "positive":
            try:
                # lead_assignments.status CHECK allows only new/contacted/won/rejected/expired.
                await aexec(sb.table("lead_assignments").update({"status": "contacted"}).eq("id", assignment_id).eq("status", "new"))
            except Exception:
                logger.warning("positive-reply status update failed assignment=%s", assignment_id, exc_info=True)

    if category != "opt_out":
        # Every real reply reaches the operator (Telegram if configured, plus an in-app activity).
        from app.integrations.prod.unsubscribe import notify_tenant
        await notify_tenant(tenant_id, f"Reply from {from_email} ({category}): {body[:140]}")

    # Attribute replies back to an autonomous campaign when applicable.
    try:
        if assignment_id:
            ar = (await aexec(sb.table("lead_assignments").select("source_campaign_id,lead_id").eq("id", assignment_id).limit(1))).data or []
            cid = (ar[0] if ar else {}).get("source_campaign_id")
            if cid:
                day = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).date().isoformat()
                cur = (await aexec(sb.table("autonomous_campaign_daily").select("replies,positive_replies").eq("campaign_id", cid).eq("day", day).limit(1))).data or []
                r0 = cur[0] if cur else {}
                (await aexec(sb.table("autonomous_campaign_daily").upsert({
                    "campaign_id": cid, "day": day,
                    "replies": int(r0.get("replies") or 0) + 1,
                    "positive_replies": int(r0.get("positive_replies") or 0) + (1 if category == "positive" else 0),
                }, on_conflict="campaign_id,day")))
                (await aexec(sb.table("lead_assignments").update({"last_replied_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(), "lifecycle_stage": "engaged"}).eq("id", assignment_id)))
    except Exception:
        logger.debug("campaign reply attribution skipped", exc_info=True)

    # Durable in-app record of the reply. notify_tenant above is the push
    # channel (and only fires for positives); this is the bell badge, and
    # it fires for every category so nothing gets missed.
    try:
        from app.integrations.prod.notifications import reply_received
        reply_received(tenant_id, category, from_email, assignment_id or "")
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)

    # Close the A/B loop: credit the copy variant that earned this reply.
    # Silent when the send wasn't tagged with a variant (manual sends,
    # or anything sent before NEXT_PHASE_TEMPLATES.sql was applied).
    try:
        from app.integrations.prod.email_copy_library import attribute_reply
        attribute_reply(
            tenant_id,
            assignment_id=assignment_id,
            from_email=from_email,
            category=category,
        )
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)

    try:
        from app.integrations.prod.agent_run_evidence import record_outcomes
        items = [("outreach", "reply_handling", {"category": category, "assignment_id": assignment_id})]
        if category == "opt_out":
            items += [("compliance", "opt_out", {"suppression_added": bool(optout_result.get("ok")), "assignment_id": assignment_id}),
                      ("learning", "feedback_signal", {"signal": "opt_out", "assignment_id": assignment_id})]
        await record_outcomes(tenant_id, None, items, "inbound-reply")
    except Exception as exc:
        logger.debug("reply agent evidence skipped: %s", type(exc).__name__)

    # Not queued: report failure so the mail is delivered again; the duplicate branch above then only re-queues it.
    return {"ok": queued, "tenant_id": tenant_id, "assignment_id": assignment_id, "category": category}


def _from_s3(message: dict) -> Optional[str]:
    """A mail the receipt rule saved to S3 (SNS carries only up to 150 KB). Read from our own bucket and no other."""
    action = (message.get("receipt") or {}).get("action") or {}
    bucket = (os.getenv("SES_INBOUND_BUCKET") or "").strip()
    if action.get("type") != "S3" or not bucket or action.get("bucketName") != bucket:
        return None
    from app.integrations.prod import ses_domain
    # shortcut: the first 10 MB only; the text of a reply comes before its attachments.
    body = ses_domain._client("s3").get_object(Bucket=bucket, Key=action.get("objectKey") or "")["Body"]
    return body.read(10_000_000).decode("utf-8", errors="replace")


async def handle_sns_payload(body: dict) -> dict:
    """SNS wraps SES-received mail (or handles the subscription handshake)."""
    msg_type = body.get("Type")
    if msg_type == "SubscriptionConfirmation":
        url = body.get("SubscribeURL")
        from app.integrations.prod.net_safety import is_valid_sns_subscribe_url
        if url and not is_valid_sns_subscribe_url(url):
            return {"ok": False, "error": "invalid_subscribe_url"}
        if url:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.get(url)
        return {"ok": True, "confirmed": True}

    if msg_type != "Notification":
        return {"ok": False, "error": f"unhandled_sns_type_{msg_type}"}

    message = body.get("Message")
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except Exception:
            return {"ok": False, "error": "unparseable_sns_message"}

    message = message or {}
    # Bounces and complaints share this topic; the events webhook handles them.
    kind = message.get("notificationType") or message.get("eventType")
    if kind and kind != "Received":
        return {"ok": True, "ignored": kind}
    raw_mime = message.get("content") or message.get("mail", {}).get("content") or await offload(_from_s3, message)
    if not raw_mime:
        return {"ok": False, "error": "no_email_content_in_sns_message: check your SES receipt rule action is set to SNS with raw email included"}

    return await handle_reply(raw_mime)
