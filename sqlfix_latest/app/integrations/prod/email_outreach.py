"""
Lead email outreach — Resend or SMTP.
Single send + bulk send with merge fields and rate limiting.
"""
from __future__ import annotations

from app.services.aio import aexec, offload, to_async
import asyncio
import logging
import os
import re
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.email_outreach")

_VAR = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

# Safety caps
MAX_BULK = int(os.getenv("EMAIL_BULK_MAX", "100"))

BULK_DELAY_SEC = float(os.getenv("EMAIL_BULK_DELAY_SEC", "0.4"))

# Daily free-tier style caps (env override). 0 = unlimited for that provider.
RESEND_DAILY_LIMIT = int(os.getenv("RESEND_DAILY_LIMIT", "100"))
BREVO_DAILY_LIMIT = int(os.getenv("BREVO_DAILY_LIMIT", "300"))
SMTP_DAILY_LIMIT = int(os.getenv("SMTP_DAILY_LIMIT", "30"))


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _get_daily_sent(provider: str) -> int:
    """How many emails this provider sent today (UTC)."""
    try:
        sb = _sb()
        day = _today()
        r = (
            sb.table("email_provider_daily")
            .select("sent_count")
            .eq("day", day)
            .eq("provider", provider)
            .limit(1)
            .execute()
        )
        rows = r.data or []
        return int((rows[0] or {}).get("sent_count") or 0) if rows else 0
    except Exception:
        return 0


def _bump_daily_sent(provider: str, n: int = 1) -> None:
    try:
        sb = _sb()
        day = _today()
        cur = _get_daily_sent(provider)
        sb.table("email_provider_daily").upsert(
            {"day": day, "provider": provider, "sent_count": cur + n},
            on_conflict="day,provider",
        ).execute()
    except Exception as e:
        logger.debug("email_provider_daily bump: %s", e)


def _limit_for(provider: str) -> int:
    return {
        "resend": RESEND_DAILY_LIMIT,
        "brevo": BREVO_DAILY_LIMIT,
        "smtp": SMTP_DAILY_LIMIT,
    }.get(provider, 0)


def _provider_under_limit(provider: str) -> bool:
    lim = _limit_for(provider)
    if lim <= 0:
        return True
    return _get_daily_sent(provider) < lim


# These providers ban unsolicited mail, so they carry account mail only (send_email), never outreach.
_NO_COLD_EMAIL_HOSTS = ("resend.com", "brevo.com", "sendinblue.com")


def _cold_provider_error() -> str | None:
    host = (os.getenv("SMTP_HOST") or "").strip().lower()
    if not host or not (os.getenv("EMAIL_FROM") or os.getenv("SMTP_FROM") or os.getenv("SMTP_USER")):
        return "no_email_provider_configured"
    if host.endswith(_NO_COLD_EMAIL_HOSTS):
        return "provider_forbids_cold_email"
    return None


def _sb():
    return get_supabase()


def _is_operator(tenant_id: str) -> bool:
    """Only our own workspace may use the server's mailbox: it is on our account, so a customer's cold mail there is ours to answer for."""
    try:
        rows = _sb().table("tenants").select("is_operator").eq("id", tenant_id).limit(1).execute().data or []
    except Exception:
        return False
    return bool(rows and rows[0].get("is_operator"))


async def mail_ready(tenant_id: str) -> bool:
    """Whether ``send_for_tenant`` has a sender with room to send, in the order it tries them."""
    try:
        row = ((await aexec(_sb().table("tenant_email_settings").select("*").eq("tenant_id", tenant_id).limit(1))).data or [None])[0]
    except Exception:
        row = None
    if row and (row.get("domain") or row.get("from_email")):
        from app.integrations.prod.ses_domain import ses_configured, setup_missing
        sender = str(row.get("from_email") or "").strip().rsplit("@", 1)[-1].lower()
        return bool(row.get("domain_verified") and sender == str(row.get("domain") or "").strip().lower() and ses_configured()
                    and not setup_missing())
    from app.integrations.prod import mailboxes
    has_boxes, box = await offload(lambda: mailboxes.pick(tenant_id, _sb()))
    # Every mailbox at today's limit is the same as no sender: a booking is then taken at once, not refused.
    if has_boxes:
        return box is not None
    return _cold_provider_error() is None and await offload(_is_operator, tenant_id)


def reply_address(tenant_id: str) -> Optional[str]:
    """Where a reply must go for the app to see it: stop the follow-ups, take the opt-out, file it in the CRM."""
    reply_domain = (os.getenv("REPLY_DOMAIN") or "").strip()
    return f"replies+{tenant_id}@{reply_domain}" if reply_domain else None


def booking_link(tenant_id: str) -> str:
    """The customer's meeting booking page, or "" when none is saved."""
    rows = _sb().table("tenant_email_settings").select("booking_url").eq("tenant_id", tenant_id).limit(1).execute().data or []
    if url := str((rows[0] if rows else {}).get("booking_url") or ""):
        return url
    try:  # no link of their own: our booking page, when they made one
        from app.api.prod.booking_pages_api import default_page
        return default_page(tenant_id)
    except Exception:
        return ""


def render_merge(text: str, lead: dict[str, Any], extra: Optional[dict] = None) -> str:
    data = {
        "name": lead.get("name") or lead.get("company_name") or "there",
        "company": lead.get("name") or lead.get("company_name") or "",
        "city": lead.get("city") or "",
        "owner": lead.get("decision_maker_name") or lead.get("owner_name") or "",
        "email": lead.get("email") or "",
        "phone": lead.get("phone_e164") or lead.get("phone") or "",
        "website": lead.get("website") or "",
        "pitch": lead.get("pitch_line") or lead.get("talking_points") or "",
        "tier": lead.get("tier") or "",
        "unsubscribe_url": lead.get("_unsubscribe_url") or "",
    }
    # Names a template author naturally reaches for (the column names) resolve to the same value.
    for alias, key in (("company_name", "company"), ("business_name", "company"), ("first_name", "owner_first"), ("owner_name", "owner"),
                       ("full_name", "owner"), ("phone_number", "phone"), ("website_url", "website")):
        data.setdefault(alias, data.get(key, ""))
    data["owner_first"] = (data.get("owner") or "").split(" ")[0]
    data["first_name"] = data["owner_first"]
    if extra:
        data.update({k: str(v) for k, v in extra.items() if v is not None})

    def repl(m):
        # An unknown tag is dropped, not sent: a prospect must never see "{{company_name}}" in their inbox.
        return str(data.get(m.group(1), ""))

    out = _VAR.sub(repl, text or "")
    # "Hi {{owner}}," with no owner would read "Hi ,". Fall back to a plain greeting.
    out = re.sub(r"\b(Hi|Hello|Hey|Dear)\s*,", r"\1 there,", out)
    return re.sub(r"\b(Hi|Hello|Hey|Dear)\s+(?=[,!.])", r"\1 there", out)


def unresolved_tags(text: str) -> list[str]:
    """Merge tags still present in a rendered message. Rendering drops unknown tags, so this is a belt-and-braces check at send time."""
    return re.findall(r"\{\{\s*[A-Za-z0-9_.]+\s*\}\}", text or "")


@to_async
def is_email_opted_out(tenant_id: str, email: str) -> bool:
    """Checked before every send, regardless of provider — CAN-SPAM baseline."""
    if not email:
        return False
    try:
        rows = (
            _sb()
            .table("email_optouts")
            .select("id")
            .eq("email", email.strip().lower())
            .or_(f"tenant_id.eq.{tenant_id},tenant_id.is.null")
            .limit(1)
            .execute()
            .data
        )
        if rows:
            return True
        # Opt-outs are permanent and global: another tenant's/campaign's unsubscribe counts too.
        return bool(_sb().table("global_opt_out").select("email").eq("email", email.strip().lower()).limit(1).execute().data)
    except Exception:
        logger.warning("opt-out check failed, blocking send to be safe", exc_info=True)
        return True  # fail closed — same convention as suppression/first_touch checks


_DNS_UP: bool = False


async def email_deliverable(email: str) -> bool:
    """MX/A gate for the send path. Unlike the opt-out check this fails *open*
    on infrastructure trouble: if our own resolver is down, every domain looks
    dead and a fail-closed gate would silently halt all outreach. A domain
    that resolves cleanly as "no MX" is still blocked.

    Set EMAIL_MX_GATE=0 to disable (e.g. sandboxed CI with no DNS)."""
    if os.getenv("EMAIL_MX_GATE", "1") not in ("1", "true", "True"):
        return True
    from app.integrations.prod.verify import email_has_mx
    from app.integrations.prod.utils import is_valid_email

    if not is_valid_email(email):
        return False
    if await email_has_mx(email):
        return True
    # Negative result — confirm the resolver actually works before trusting it.
    # Only the positive probe is cached, so a DNS outage doesn't leave the gate
    # wedged open for the rest of the process lifetime.
    global _DNS_UP
    if not _DNS_UP:
        _DNS_UP = await email_has_mx("probe@gmail.com")
        if not _DNS_UP:
            logger.warning("DNS resolution unavailable; MX gate failing open")
            return True
    return False


async def send_via_resend(
    to: str,
    subject: str,
    html: str,
    text: str = "",
    from_addr: Optional[str] = None,
    reply_to: Optional[str] = None,

    unsubscribe_url_value: Optional[str] = None,
    provider_operation_id: Optional[str] = None,
    extra_headers: Optional[dict] = None,
) -> dict:
    key = os.getenv("RESEND_API_KEY")
    from_addr = from_addr or os.getenv("RESEND_FROM") or os.getenv("EMAIL_FROM")
    if not key or not from_addr:
        return {"ok": False, "error": "resend_not_configured", "provider": "resend"}
    payload: dict[str, Any] = {
        "from": from_addr,
        "to": [to],
        "subject": subject,
        "html": html,
    }
    if text:
        payload["text"] = text
    if reply_to:
        payload["reply_to"] = reply_to
    if unsubscribe_url_value:
        payload["headers"] = {"List-Unsubscribe": f"<{unsubscribe_url_value}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    if extra_headers:
        payload["headers"] = {**payload.get("headers", {}), **extra_headers}
    if extra_headers:
        payload["headers"] = {**payload.get("headers", {}), **extra_headers}
    base = "https://api.resend.com"
    # Test hook, like RAZORPAY_API_BASE: ignored in production and staging.
    if os.getenv("ENVIRONMENT", "development").strip().lower() not in ("production", "prod", "staging"):
        base = os.getenv("RESEND_API_BASE", "").strip().rstrip("/") or base
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"{base}/emails",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    **({"Idempotency-Key": provider_operation_id} if provider_operation_id else {}),
                },
                json=payload,
            )
            if r.status_code >= 300:
                return {"ok": False, "error": r.text[:400], "provider": "resend"}
            return {"ok": True, "provider": "resend", "provider_id": r.json().get("id")}
    except Exception as e:
        return {"ok": False, "error": str(e), "provider": "resend", "uncertain": not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))}


def _ses_region(host: str) -> str:
    m = re.fullmatch(r"email-smtp(?:-fips)?\.([a-z0-9-]+)\.amazonaws\.com", (host or "").strip().lower())
    return m[1] if m else ""


def _keep_data_reply(host: str, s, into: list) -> None:
    """For SES, note what it answers to the message itself: Python's ``sendmail`` drops it."""
    if not _ses_region(host):
        return
    data = s.data

    def keep(msg):
        code, reply = data(msg)
        into.append(reply)
        return code, reply
    s.data = keep


def _ses_message_id(host: str, replies: list) -> Optional[str]:
    """SES replaces our Message-ID and names its own in ``250 Ok <id>``. Replies and follow-ups thread on that one."""
    region = _ses_region(host)
    words = replies[-1].decode("ascii", "replace").split() if region and replies else []
    if len(words) != 2 or words[0].lower() != "ok":
        return None
    return f"<{words[1]}@{'email' if region == 'us-east-1' else region}.amazonses.com>"


def send_via_smtp_sync(
    to: str,
    subject: str,
    html: str,
    text: str = "",
    from_addr: Optional[str] = None,
    reply_to: Optional[str] = None,

    unsubscribe_url_value: Optional[str] = None,
    extra_headers: Optional[dict] = None,
    box: Optional[dict] = None,
) -> dict:
    """``box`` is a customer's mailbox settings; without it the platform mailbox from the environment sends."""
    if box and box.get("api"):
        host, port, user, password, use_tls = box["api"], 0, None, None, False
        from_addr = box["from_email"]
    elif box:
        host, port, user, password = box["host"], int(box.get("port") or 587), box["user"], box["password"]
        from_addr = box["from_email"]
        use_tls = port != 465
    else:
        host, port = os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "587"))
        user, password = os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD")
        from_addr = from_addr or os.getenv("SMTP_FROM") or os.getenv("EMAIL_FROM") or user
        use_tls = os.getenv("SMTP_TLS", "1") not in ("0", "false", "no")
    if not (host and from_addr):
        return {"ok": False, "error": "smtp_not_configured", "provider": "smtp"}
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to
    # Stored as email_sends.provider_id so IMAP replies can be matched via In-Reply-To.
    message_id = make_msgid(domain=from_addr.rsplit("@", 1)[-1].strip("> ") or None)
    msg["Message-ID"] = message_id
    if reply_to:
        msg["Reply-To"] = reply_to
    if unsubscribe_url_value:
        msg["List-Unsubscribe"] = f"<{unsubscribe_url_value}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    for name, value in (extra_headers or {}).items():
        msg[name] = value
    if text:
        msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html or text or "", "html", "utf-8"))
    handed_over = sent = False
    replies: list = []
    context = ssl.create_default_context()  # the server must prove who it is before it gets the password
    try:
        if box and box.get("api"):
            from app.integrations.prod import mailboxes
            handed_over = True
            mailboxes.send_api(box, msg.as_bytes())
            sent = True
        elif use_tls:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.ehlo()
                s.starttls(context=context)
                if user and password:
                    s.login(user, password)
                handed_over = True
                _keep_data_reply(host, s, replies)
                s.sendmail(from_addr, [to], msg.as_string())
                sent = True
        else:
            with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as s:
                if user and password:
                    s.login(user, password)
                handed_over = True
                _keep_data_reply(host, s, replies)
                s.sendmail(from_addr, [to], msg.as_string())
                sent = True
        return {"ok": True, "provider": "smtp", "provider_id": _ses_message_id(host, replies) or message_id}
    except Exception as e:
        if sent:
            return {"ok": True, "provider": "smtp", "provider_id": _ses_message_id(host, replies) or message_id}
        refused = isinstance(e, (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused)) or 400 <= getattr(getattr(e, "response", None), "status_code", 0) < 500
        # No answer after handing the mail over: it may have gone out, so the caller must not send it again.
        return {"ok": False, "error": str(e), "provider": "smtp", "provider_id": message_id, "uncertain": handed_over and not refused}



async def send_via_brevo(
    to: str,
    subject: str,
    html: str,
    text: str = "",
    from_addr: Optional[str] = None,
    reply_to: Optional[str] = None,

    unsubscribe_url_value: Optional[str] = None,
    provider_operation_id: Optional[str] = None,
    extra_headers: Optional[dict] = None,
) -> dict:
    """Brevo (Sendinblue) transactional API — free tier ~300 emails/day."""
    key = os.getenv("BREVO_API_KEY") or os.getenv("SENDINBLUE_API_KEY")
    from_addr = from_addr or os.getenv("BREVO_FROM") or os.getenv("EMAIL_FROM") or os.getenv("RESEND_FROM")
    if not key or not from_addr:
        return {"ok": False, "error": "brevo_not_configured", "provider": "brevo"}
    # Parse "Name <email@x.com>" or plain email
    from_name = None
    from_email = from_addr
    if "<" in from_addr and ">" in from_addr:
        from_name = from_addr.split("<")[0].strip().strip('"')
        from_email = from_addr.split("<")[1].split(">")[0].strip()
    payload: dict[str, Any] = {
        "sender": {"email": from_email},
        "to": [{"email": to}],
        "subject": subject,
        "htmlContent": html,
    }
    if from_name:
        payload["sender"]["name"] = from_name
    if text:
        payload["textContent"] = text
    if reply_to:
        payload["replyTo"] = {"email": reply_to}
    if unsubscribe_url_value:
        payload["headers"] = {"List-Unsubscribe": f"<{unsubscribe_url_value}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    if extra_headers:
        payload["headers"] = {**payload.get("headers", {}), **extra_headers}
    if extra_headers:
        payload["headers"] = {**payload.get("headers", {}), **extra_headers}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={
                    "api-key": key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    **({"Idempotency-Key": provider_operation_id} if provider_operation_id else {}),
                },
                json=payload,
            )
            if r.status_code in (200, 201, 202):
                data = r.json() if r.content else {}
                return {
                    "ok": True,
                    "provider": "brevo",
                    "provider_id": str(data.get("messageId") or data.get("message_id") or ""),
                }
            return {
                "ok": False,
                "error": f"brevo_{r.status_code}: {(r.text or '')[:200]}",
                "provider": "brevo",
            }
    except Exception as e:
        return {"ok": False, "error": str(e)[:300], "provider": "brevo", "uncertain": not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))}


async def send_email(
    to: str,
    subject: str,
    html: str,
    text: str = "",
    from_addr: Optional[str] = None,
    reply_to: Optional[str] = None,
    unsubscribe_url_value: Optional[str] = None,
) -> dict:
    """Prefer Resend; fall back to SMTP if Resend missing or fails config."""
    provider = (os.getenv("EMAIL_PROVIDER") or "auto").lower()
    # Explicit provider first
    if provider == "resend":
        return await send_via_resend(to, subject, html, text, from_addr, reply_to, unsubscribe_url_value)
    if provider in ("brevo", "sendinblue"):
        return await send_via_brevo(to, subject, html, text, from_addr, reply_to, unsubscribe_url_value)
    if provider == "smtp":
        return await asyncio.to_thread(
            send_via_smtp_sync, to, subject, html, text, from_addr, reply_to, unsubscribe_url_value
        )
    # auto: try Resend → Brevo → SMTP
    if provider == "auto":
        r = await send_via_resend(to, subject, html, text, from_addr, reply_to, unsubscribe_url_value)
        if r.get("ok") or r.get("uncertain"):
            return r
        r2 = await send_via_brevo(to, subject, html, text, from_addr, reply_to, unsubscribe_url_value)
        if r2.get("ok") or r2.get("uncertain"):
            return r2
        r3 = await asyncio.to_thread(
            send_via_smtp_sync, to, subject, html, text, from_addr, reply_to, unsubscribe_url_value
        )
        if r3.get("ok"):
            return r3
        # return last meaningful error
        for cand in (r3, r2, r):
            if cand and cand.get("error") and cand.get("error") not in (
                "resend_not_configured", "brevo_not_configured", "smtp_not_configured"
            ):
                return cand
        return r3 if r3 else (r2 if r2 else r)
    return {"ok": False, "error": "no_email_provider_configured"}


@to_async
def _log_send(
    tenant_id: str,
    assignment_id: Optional[str],
    lead_id: Optional[str],
    to_email: str,
    subject: str,
    status: str,
    provider: str = "",
    provider_id: Optional[str] = None,
    error: str = "",
    variant_key: Optional[str] = None,
    variant_category: Optional[str] = None,
    campaign_id: Optional[str] = None,
) -> None:
    try:
        _sb().table("email_sends").insert({
            "tenant_id": tenant_id,
            "assignment_id": assignment_id,
            "lead_id": lead_id,
            "to_email": to_email,
            "subject": subject[:300],
            "status": status,
            "provider": provider or None,
            "provider_id": provider_id,
            "error": (error or "")[:500] or None,
            # Carried so an inbound reply can be credited back to the copy
            # variant that earned it. Columns added by NEXT_PHASE_TEMPLATES.sql.
            "variant_key": variant_key,
            "variant_category": variant_category,
            "campaign_id": campaign_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception as e:
        # table may not exist yet — soft fail
        logger.warning("email_sends log: %s", e)


@to_async
def _activity(
    tenant_id: str,
    assignment_id: Optional[str],
    subject: str,
    to_email: str,
    ok: bool,
) -> None:
    if not assignment_id:
        return
    try:
        _sb().table("lead_activities").insert({
            "tenant_id": tenant_id,
            "assignment_id": assignment_id,
            "activity_type": "email",
            "title": f"Email: {subject[:80]}",
            "body": f"To: {to_email} — {'sent' if ok else 'failed'}",
            "meta": {"to": to_email, "ok": ok},
        }).execute()
    except Exception:
        try:
            _sb().table("activities").insert({
                "tenant_id": tenant_id,
                "assignment_id": assignment_id,
                "activity_type": "email",
                "title": f"Email: {subject[:80]}",
                "body": f"To: {to_email}",
            }).execute()
        except Exception as e:
            logger.warning("activity log: %s", e)


def tenant_from_email(tenant_id: str) -> str:
    """The address this tenant actually sends from — needed to attribute
    a send to a sending *domain* for cap/warm-up purposes. Falls back to
    the platform default so caps still apply before a tenant verifies
    their own domain."""
    try:
        row = (
            _sb()
            .table("tenant_email_settings")
            .select("from_email")
            .eq("tenant_id", tenant_id)
            .limit(1)
            .execute()
            .data
            or [None]
        )[0]
        if row and row.get("from_email"):
            return row["from_email"]
    except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
    return os.getenv("DEFAULT_FROM_EMAIL", "") or os.getenv("RESEND_FROM", "")


async def load_email_evidence(lead: dict) -> dict:
    """The lead with its email-verification evidence attached.

    leads_global.email_status was never written back (all rows read 'unknown'); the real evidence is the enrichment row (email_valid)
    and lead_verification_observations. Merge them so contact_state.email_level, the one definition of "verified", sees what the
    pipeline saw. Never overwrites a status the lead already has."""
    out = dict(lead)
    lead_id = out.get("id")
    if not lead_id or not out.get("email"):
        return out
    sb = _sb()
    try:
        en = (await aexec(sb.table("enrichment").select("email,email_valid,email_mx_ok,emails").eq("lead_id", lead_id).limit(1))).data or []
        if en and str(en[0].get("email") or "").lower() == str(out.get("email") or "").lower():
            if out.get("email_valid") is None:
                out["email_valid"] = en[0].get("email_valid")
            if out.get("email_mx_ok") is None:
                out["email_mx_ok"] = en[0].get("email_mx_ok")
        obs = (await aexec(sb.table("lead_verification_observations").select("status,provider,confidence")
               .eq("lead_id", lead_id).eq("contact_type", "email").order("verified_at", desc=True).limit(5))).data or []
        if obs and not out.get("email_verification"):
            out["email_verification"] = {"observations": [{"status": o.get("status"), "provider": o.get("provider"),
                                                           "confidence": o.get("confidence"), "mx_found": o.get("status") == "syntax_mx_valid"} for o in obs]}
    except Exception as exc:  # evidence is additive: failing to load it must not turn into a send
        logging.getLogger(__name__).warning("email evidence unavailable: %s", exc)
    return out


def outreach_block_reason(lead: dict, *, require_verified_email: bool = True, exclude_eu_uk: bool = True) -> Optional[str]:
    """Why this lead must not be emailed, or None. Pure, so every send path and the tests share one definition."""
    from app.integrations.prod.contact_state import email_level
    from app.integrations.prod.outreach_compliance import is_eu_uk
    if require_verified_email and email_level(lead) is None:
        return "email_not_verified"
    if exclude_eu_uk and is_eu_uk(lead):
        return "eu_uk_excluded"
    return None


async def rfc_message_id(provider: str, provider_id: str) -> Optional[str]:
    """The Message-ID header the recipient saw, from the id the provider returned at send time. None when it can't be known.

    SMTP and Brevo return the header itself. SES returns an id it embeds as <id@email.amazonses.com> (region-named outside
    us-east-1). Resend returns an email id; its Message-ID comes from GET /emails/{id}."""
    pid = (provider_id or "").strip()
    if not pid:
        return None
    if pid.startswith("<") and pid.endswith(">"):
        return pid
    if provider == "ses":
        region = (os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1").strip()
        return f"<{pid}@{'email' if region == 'us-east-1' else region}.amazonses.com>"
    if provider == "resend" and os.getenv("RESEND_API_KEY"):
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.get(f"https://api.resend.com/emails/{pid}", headers={"Authorization": f"Bearer {os.environ['RESEND_API_KEY']}"})
            mid = str((r.json() or {}).get("message_id") or "") if r.status_code == 200 else ""
            return mid if mid.startswith("<") else None
        except Exception as exc:
            logger.info("resend message_id lookup failed: %s", type(exc).__name__)
    return None


async def send_to_lead(
    tenant_id: str,
    assignment_id: str,
    subject: str,
    body_html: str,
    body_text: str = "",
    reply_to: Optional[str] = None,
    enforce_policy: bool = False,
    campaign_id: Optional[str] = None,
    provider_operation_id: Optional[str] = None,
    require_verified_email: Optional[bool] = None,
    exclude_eu_uk: Optional[bool] = None,
    extra_headers: Optional[dict] = None,
) -> dict:
    """require_verified_email / exclude_eu_uk default to ON for every caller (manual, bulk, automation, agent, sequence); a campaign
    passes its own policy. They used to be enforced for campaign enrollments only, so a bulk send or an automation "send_email"
    action could mail an unverified or EU/UK address.

    enforce_policy=True adds the business-hours + minimum-touch-gap
    gates on top of the domain daily cap. Automations (sequences) set it;
    a human clicking "send" in the UI doesn't, because a click is an
    explicit intent that shouldn't be silently deferred. The domain cap
    is enforced either way — that one protects deliverability, not
    politeness."""
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("email_send")
    sb = _sb()
    rows = (
        (await aexec(sb.table("lead_assignments")
        .select("id, lead_id, tenant_id")
        .eq("id", assignment_id)
        .eq("tenant_id", tenant_id)
        .limit(1)))
        .data
        or []
    )
    if not rows:
        return {"ok": False, "error": "assignment_not_found"}
    a = rows[0]
    leads = (
        (await aexec(sb.table("leads_global")
        .select("*")
        .eq("id", a["lead_id"])
        .limit(1)))
        .data
        or []
    )
    if not leads:
        return {"ok": False, "error": "lead_not_found"}
    lead = leads[0]
    # enrichment email fallback
    if not lead.get("email"):
        try:
            en = (
                (await aexec(sb.table("enrichment")
                .select("email, pitch_line, owner_name")
                .eq("lead_id", a["lead_id"])
                .limit(1)))
                .data
                or []
            )
            if en:
                lead["email"] = lead.get("email") or en[0].get("email")
                lead["pitch_line"] = lead.get("pitch_line") or en[0].get("pitch_line")
                lead["owner_name"] = lead.get("owner_name") or en[0].get("owner_name")
        except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)

    to = (lead.get("email") or "").strip()
    if not to or "@" not in to:
        return {"ok": False, "error": "no_email_on_lead"}

    if await is_email_opted_out(tenant_id, to):
        await _log_send(tenant_id, assignment_id, a["lead_id"], to, subject, "skipped_optout", provider="", provider_id=None, error="")
        return {"ok": False, "error": "recipient_opted_out", "to": to}

    # Central outreach safety gate: the same rules for every send path.
    blocked = outreach_block_reason(
        await load_email_evidence(lead), require_verified_email=True if require_verified_email is None else require_verified_email,
        exclude_eu_uk=True if exclude_eu_uk is None else exclude_eu_uk,
    )
    if blocked:
        await _log_send(tenant_id, assignment_id, a["lead_id"], to, subject, f"skipped_{blocked}", provider="", provider_id=None, error=blocked, campaign_id=campaign_id)
        return {"ok": False, "error": blocked, "to": to}

    # CAN-SPAM: no send without sender identity, postal address and product description.
    from app.integrations.prod import outreach_compliance
    profile = await offload(outreach_compliance.outreach_profile, tenant_id)
    missing = [k for k in outreach_compliance.REQUIRED if not profile[k]]
    if missing:
        return {"ok": False, "error": "sender_profile_incomplete", "missing": missing, "to": to}

    # Deliverability gate: never spend sender reputation on an address whose
    # domain has no MX/A record. Discovery-time verification (pipeline_hooks)
    # can be stale or absent for CSV-imported leads, so re-check at send time.
    # Result is cached in-process for an hour by verify.email_has_mx.
    if not await email_deliverable(to):
        await _log_send(
            tenant_id, assignment_id, a["lead_id"], to, subject,
            "skipped_undeliverable", provider="", provider_id=None, error="no_mx", campaign_id=campaign_id,
        )
        return {"ok": False, "error": "email_undeliverable", "to": to}

    # Deliverability + politeness gates (send_policy.py). A "not now"
    # here is a deferral, not a failure — the caller reschedules.
    from app.integrations.prod import send_policy

    from_addr = (await offload(tenant_from_email, tenant_id))
    gate = send_policy.can_send_now(
        tenant_id,
        lead,
        assignment_id=assignment_id if enforce_policy else None,
        from_email=from_addr,
        respect_hours=enforce_policy,
    )
    if not gate["ok"]:
        await _log_send(
            tenant_id, assignment_id, a["lead_id"], to, subject,
            f"deferred_{gate['reason']}", provider="", provider_id=None, error="",
        )
        return {
            "ok": False,
            "deferred": True,
            "error": gate["reason"],
            "retry_after": gate["retry_after"],
            "to": to,
        }

    # 9.0: atomically reserve sender-domain capacity before provider IO.
    sending_domain = send_policy.sending_domain(from_addr)
    if not await offload(send_policy.reserve_domain_slot, tenant_id, sending_domain):
        await _log_send(tenant_id, assignment_id, a["lead_id"], to, subject, "deferred_domain_capacity", provider="", provider_id=None, error="daily_domain_cap")
        return {"ok": False, "deferred": True, "error": "daily_domain_cap", "retry_after": send_policy.next_business_window(lead).isoformat(), "to": to}

    # Default reply_to to the tenant's plus-tagged inbound routing address
    # if the caller didn't specify one — without this, a reply has nowhere
    # to land and inbound_email.py can't route it back to this tenant.
    reply_to = reply_to or reply_address(tenant_id)

    from app.integrations.prod.unsubscribe import unsubscribe_url
    lead["_unsubscribe_url"] = unsubscribe_url(tenant_id, to)

    extra = {}
    if "booking_link" in f"{subject}{body_html}{body_text}":
        extra["booking_link"] = await offload(booking_link, tenant_id)
    subj = render_merge(subject, lead, extra)
    html = render_merge(body_html, lead, extra)
    text = render_merge(body_text or re.sub(r"<[^>]+>", " ", body_html), lead, extra)
    # Always append, regardless of whether the template author remembered
    # {{unsubscribe_url}} — CAN-SPAM requires this on every commercial send,
    # so it shouldn't depend on template authoring discipline.
    unsub = lead["_unsubscribe_url"]
    if unsub and unsub not in html:
        html += f'<p style="font-size:11px;color:#888;margin-top:24px;">Don\'t want these emails? <a href="{unsub}">Unsubscribe</a></p>'
        text += f"\n\nUnsubscribe: {unsub}"
    f_html, f_text = outreach_compliance.footer(profile)
    html += f_html
    text += f_text
    leftover = unresolved_tags(subj) + unresolved_tags(html) + unresolved_tags(text)
    if leftover:
        await _log_send(tenant_id, assignment_id, a["lead_id"], to, subj, "skipped_unresolved_merge_tag", provider="", provider_id=None, error=",".join(leftover[:5]), campaign_id=campaign_id)
        return {"ok": False, "error": "unresolved_merge_tag", "tags": leftover[:5], "to": to}

    result = await send_for_tenant(
        tenant_id, to, subj, html, text, reply_to=reply_to,
        unsubscribe_url_value=unsub,
        provider_operation_id=provider_operation_id,
        extra_headers=extra_headers,
    )
    accepted = bool(result.get("ok") or result.get("uncertain"))
    status = "sent" if result.get("ok") else "unconfirmed" if accepted else "failed"
    if accepted:
        # Domain capacity was already atomically reserved before provider IO.
        send_policy.record_touch(tenant_id, assignment_id, "email", {"subject": subj[:120]})
        try:
            (await aexec(sb.table("lead_assignments").update({"last_contacted_at": datetime.now(timezone.utc).isoformat(), "lifecycle_stage": "contacted"}).eq("id", assignment_id).eq("tenant_id", tenant_id)))
        except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
    if not accepted:
        await offload(send_policy.release_domain_slot, tenant_id, sending_domain)
    await _log_send(
        tenant_id, assignment_id, a["lead_id"], to, subj, status,
        provider=result.get("provider") or "",
        provider_id=result.get("provider_id"),
        error=result.get("error") or "",
        campaign_id=campaign_id,
    )
    await _activity(tenant_id, assignment_id, subj, to, bool(result.get("ok")))
    return {**result, "to": to, "subject": subj}


async def send_bulk(
    tenant_id: str,
    assignment_ids: list[str],
    subject: str,
    body_html: str,
    body_text: str = "",
    reply_to: Optional[str] = None,
    provider_operation_id: Optional[str] = None,
) -> dict:
    ids = list(dict.fromkeys(assignment_ids))[:MAX_BULK]
    sent = 0
    failed = 0
    skipped = 0
    details: list[dict] = []

    for aid in ids:
        r = await send_to_lead(
            tenant_id, aid, subject, body_html, body_text, reply_to,
            provider_operation_id=f"{provider_operation_id}:{aid}" if provider_operation_id else None,
        )
        if r.get("ok"):
            sent += 1
        elif r.get("error") == "no_email_on_lead":
            skipped += 1
        else:
            failed += 1
        details.append({"assignment_id": aid, **{k: r.get(k) for k in ("ok", "error", "to", "provider")}})
        if BULK_DELAY_SEC > 0:
            await asyncio.sleep(BULK_DELAY_SEC)

    return {
        "ok": True,
        "sent": sent,
        "failed": failed,
        "skipped_no_email": skipped,
        "total": len(ids),
        "details": details[:50],
    }


async def send_bulk_filtered(
    tenant_id: str,
    subject: str,
    body_html: str,
    body_text: str = "",
    tier: Optional[str] = None,
    stage: Optional[str] = None,
    only_with_email: bool = True,
    limit: int = 100,
    reply_to: Optional[str] = None,
    provider_operation_id: Optional[str] = None,
) -> dict:
    """Send to all assignments matching filters (Send all on list)."""
    sb = _sb()
    q = (
        sb.table("lead_assignments")
        .select("id, lead_id, tier, status")
        .eq("tenant_id", tenant_id)
        .not_.in_("status", ["rejected", "expired"])
        .limit(min(limit, MAX_BULK))
    )
    if tier:
        q = q.eq("tier", tier.upper())
    rows = (await aexec(q)).data or []
    # optional stage filter via join-less post filter if stage on assignment
    if stage:
        rows = [r for r in rows if (r.get("status") or "").lower() == stage.lower() or (r.get("stage_slug") or "") == stage]

    ids = [r["id"] for r in rows]
    if only_with_email and ids:
        # filter to those with email
        lead_ids = [r["lead_id"] for r in rows]
        leads = (
            (await aexec(sb.table("leads_global")
            .select("id, email")
            .in_("id", lead_ids)))
            .data
            or []
        )
        with_email = {x["id"] for x in leads if x.get("email")}
        ids = [r["id"] for r in rows if r["lead_id"] in with_email]

    return await send_bulk(
        tenant_id,
        ids,
        subject,
        body_html,
        body_text,
        reply_to,
        provider_operation_id=provider_operation_id,
    )


async def send_with_cascade(
    to: str,
    subject: str,
    html: str,
    text: str = "",
    from_addr: Optional[str] = None,
    reply_to: Optional[str] = None,
    unsubscribe_url_value: Optional[str] = None,
    provider_operation_id: Optional[str] = None,
    extra_headers: Optional[dict] = None,
) -> dict:
    """Outreach from the platform mailbox (SMTP). Resend and Brevo are not used here: their rules forbid cold email."""
    error = _cold_provider_error()
    if error:
        return {"ok": False, "error": error, "hint": "Verify a sending domain in Settings, or set SMTP_HOST to a mailbox that allows outreach"}
    if not (await offload(_provider_under_limit, "smtp")):
        return {"ok": False, "error": "smtp:daily_limit", "provider": "smtp"}
    res = await asyncio.to_thread(send_via_smtp_sync, to, subject, html, text, from_addr, reply_to, unsubscribe_url_value, extra_headers)
    if res.get("ok") or res.get("uncertain"):
        await offload(_bump_daily_sent, "smtp", 1)
    return res


async def send_for_tenant(
    tenant_id: str,
    to: str,
    subject: str,
    html: str,
    text: str = "",
    reply_to: str | None = None,
    unsubscribe_url_value: str | None = None,
    provider_operation_id: str | None = None,
    extra_headers: dict | None = None,
) -> dict:
    """The customer's SES domain if they set one up, else their own mailboxes, else the platform mailbox."""
    try:
        sb = _sb()
        r = (await aexec(sb.table("tenant_email_settings").select("*").eq("tenant_id", tenant_id).limit(1)))
        row = (r.data or [None])[0]
    except Exception:
        row = None
    if row and (row.get("domain") or row.get("from_email")):
        configured_domain = str(row.get("domain") or "").strip().lower()
        configured_from = str(row.get("from_email") or "").strip()
        sender_domain = configured_from.rsplit("@", 1)[-1].lower() if "@" in configured_from else ""
        if not row.get("domain_verified"):
            return {"ok": False, "error": "tenant_sender_unverified", "provider": "ses"}
        if not configured_from or not configured_domain or sender_domain != configured_domain:
            return {"ok": False, "error": "tenant_sender_domain_mismatch", "provider": "ses"}
        from_addr = formataddr((str(row.get("from_name") or ""), configured_from))
        try:
            from app.integrations.prod.ses_domain import send_via_ses, ses_configured, setup_missing
            if setup_missing():
                return {"ok": False, "error": "ses_setup_incomplete", "provider": "ses"}
            if not ses_configured():
                return {"ok": False, "error": "ses_not_configured", "provider": "ses"}
            # Once a tenant explicitly configured an identity, do NOT silently
            # fall back to another sender. A fallback could send from the
            # platform identity or bypass the tenant's verification boundary.
            result = await send_via_ses(
                to, subject, html, text,
                from_addr=from_addr,
                reply_to=reply_to or row.get("reply_to"),
                unsubscribe_url_value=unsubscribe_url_value,
                extra_headers=extra_headers,
                tenant_id=tenant_id,
            )
            return {**result, "provider_operation_id": provider_operation_id} if provider_operation_id else result
        except Exception as e:
            logger.warning("tenant SES send failed: %s", e)
            return {"ok": False, "error": str(e)[:400], "provider": "ses"}
    from app.integrations.prod import mailboxes
    has_boxes, chosen = await offload(lambda: mailboxes.pick(tenant_id, _sb()))
    if has_boxes:  # never fall back to another sender once the customer set up their own
        if not chosen:
            return {"ok": False, "error": "smtp:daily_limit", "provider": "smtp"}
        row, box = chosen
        res = await asyncio.to_thread(send_via_smtp_sync, to, subject, html, text, None, reply_to, unsubscribe_url_value, extra_headers, box)
        if res.get("ok") or res.get("uncertain"):
            await offload(_bump_daily_sent, f"smtp:{row['id']}", 1)
        return {**res, "provider_operation_id": provider_operation_id} if provider_operation_id else res
    if not await offload(_is_operator, tenant_id):
        return {"ok": False, "error": "no_email_provider_configured", "hint": "Connect your mailbox in Settings, then send again."}
    result = await send_with_cascade(
        to, subject, html, text, reply_to=reply_to,
        unsubscribe_url_value=unsubscribe_url_value,
        provider_operation_id=provider_operation_id,
        extra_headers=extra_headers,
    )
    return {**result, "provider_operation_id": provider_operation_id} if provider_operation_id else result
