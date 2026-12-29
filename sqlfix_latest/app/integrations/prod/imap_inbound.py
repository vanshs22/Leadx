"""Poll the sending mailbox over IMAP and feed replies to inbound_email.handle_reply.

Off unless IMAP_HOST, IMAP_USER and IMAP_PASSWORD are set. Optional: IMAP_PORT (993),
IMAP_FOLDER (INBOX), IMAP_TENANT_ID (fallback when a reply cannot be matched to a send).
Stdlib only. Bounces (DSN) are suppressed, auto-replies are ignored, real replies go to handle_reply.
"""
from __future__ import annotations

import asyncio
import email
import hashlib
import imaplib
import logging
import os
import re
import ssl
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

from app.memory.supabase_client import get_supabase
from app.services.aio import aexec, offload

logger = logging.getLogger("lead_engine.imap_inbound")

_MSGID = re.compile(r"<[^<>\s]+>")
_FAILED = re.compile(r"(?im)^(?:final-recipient|original-recipient):\s*rfc822;\s*<?([^\s<>;]+@[^\s<>;]+)")


def configured() -> bool:
    return all(os.getenv(k) for k in ("IMAP_HOST", "IMAP_USER", "IMAP_PASSWORD"))


def _open(box: dict | None):
    host, port = (box["imap_host"], box.get("imap_port")) if box else (os.environ["IMAP_HOST"], os.getenv("IMAP_PORT"))
    imap = imaplib.IMAP4_SSL(host, int(port or 993), ssl_context=ssl.create_default_context(), timeout=30)
    imap.login(box["user"] if box else os.environ["IMAP_USER"], box["password"] if box else os.environ["IMAP_PASSWORD"])
    return imap


def _fetch_unseen(limit: int, client=None, box: dict | None = None) -> list[tuple[bytes, bytes]]:
    imap = client or _open(box)
    try:
        imap.select(os.getenv("IMAP_FOLDER", "INBOX"))
        if box:  # a customer's inbox: recent mail, read or not, newest first; its flags are never changed
            since = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%d-%b-%Y")
            _, data = imap.search(None, "SINCE", since)
            nums = (data[0].split() if data and data[0] else [])[::-1]
        else:
            _, data = imap.search(None, "UNSEEN")
            nums = data[0].split() if data and data[0] else []
        out = []
        for num in nums[:limit]:
            _, parts = imap.fetch(num, "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
            out.append((num, raw))
        return out
    finally:
        if client is None:
            try:
                imap.logout()
            except Exception as exc:
                logger.debug("imap logout failed: %s", exc)


def _mark_seen(nums: list[bytes], client=None, box: dict | None = None) -> None:
    if not nums:
        return
    imap = client or _open(box)
    try:
        imap.select(os.getenv("IMAP_FOLDER", "INBOX"))
        for n in nums:
            imap.store(n, "+FLAGS", "\\Seen")
    finally:
        if client is None:
            try:
                imap.logout()
            except Exception as exc:
                logger.debug("imap logout failed: %s", exc)


def _is_auto(msg: email.message.Message) -> bool:
    auto = (msg.get("Auto-Submitted") or "no").strip().lower()
    return auto != "no" or (msg.get("Precedence") or "").lower() in {"bulk", "auto_reply", "junk"} or bool(msg.get("X-Autoreply"))


_ACTION_FAILED = re.compile(r"(?im)^action:\s*failed\b")
_STATUS_5XX = re.compile(r"(?im)^status:\s*5\.\d+\.\d+")


def _is_dsn(msg: email.message.Message) -> bool:
    sender = parseaddr(msg.get("From", ""))[1].lower()
    return msg.get_content_type() == "multipart/report" or sender.startswith(("mailer-daemon@", "postmaster@"))


def _is_hard_bounce(msg: email.message.Message, text: str) -> bool:
    """Permanent failure only. Delay notices, 4.x.x soft failures and read receipts (MDN) are not bounces."""
    if "disposition-notification" in (msg.get("Content-Type") or "").lower():
        return False
    return bool(_ACTION_FAILED.search(text) and _STATUS_5XX.search(text))


async def _bounce_tenant(text: str, victim: str) -> str | None:
    """Only trust a DSN that quotes a Message-ID we sent to exactly this address (blocks spoofed bounces)."""
    ids = list(dict.fromkeys(_MSGID.findall(text)))
    if not ids:
        return None
    rows = (await aexec(get_supabase().table("email_sends").select("tenant_id").in_("provider_id", ids).eq("to_email", victim).limit(1))).data or []
    return rows[0]["tenant_id"] if rows else None


async def _tenants_for(msg: email.message.Message, from_email: str) -> list[str]:
    """Tenants this mail may belong to. The thread is certain; the sender address may match several, and then nobody guesses."""
    from app.integrations.prod.inbound_email import referenced_ids
    sb = get_supabase()
    ids = referenced_ids(msg)
    if ids:
        rows = (await aexec(sb.table("email_sends").select("tenant_id").in_("provider_id", ids).limit(50))).data or []
        if rows:
            return sorted({r["tenant_id"] for r in rows})
    rows = (await aexec(sb.table("email_sends").select("tenant_id").eq("to_email", from_email).limit(500))).data or []
    fallback = os.getenv("IMAP_TENANT_ID")
    return sorted({r["tenant_id"] for r in rows}) or ([fallback] if fallback else [])


async def _answers_us(msg: email.message.Message, from_email: str, tenant: str) -> bool:
    from app.integrations.prod.inbound_email import referenced_ids
    sb = get_supabase()
    ids = referenced_ids(msg)
    if ids and (await aexec(sb.table("email_sends").select("tenant_id").eq("tenant_id", tenant).in_("provider_id", ids).limit(1))).data:
        return True
    return bool((await aexec(sb.table("email_sends").select("tenant_id").eq("tenant_id", tenant).eq("to_email", from_email).limit(1))).data)


async def _hold_for_admin(raw: str, msg: email.message.Message, from_email: str, tenants: list[str]) -> None:
    """Keep a reply that several tenants could own until an admin picks one. An opt-out is honoured for all of them at once."""
    from app.integrations.prod.inbound_email import _extract_text, keyword_category
    from app.integrations.prod.unsubscribe import process_unsubscribe
    body = _extract_text(msg).strip()
    if keyword_category(body) == "opt_out":
        for tenant in tenants:
            await process_unsubscribe(tenant, from_email)
    await aexec(get_supabase().table("unmatched_replies").upsert({
        "message_id": (msg.get("Message-ID") or hashlib.sha256(raw.encode()).hexdigest()).strip(), "from_email": from_email,
        "subject": str(msg.get("Subject") or "")[:300], "body_text": body[:5000], "raw_mime": raw, "candidate_tenants": tenants, "status": "open",
    }, on_conflict="message_id"))


async def poll(limit: int = 50, client=None) -> dict:
    """Read replies from the platform mailbox and from every customer mailbox that has ``imap_host``."""
    if client is not None:
        return await _poll_one(limit, client)
    from app.integrations.prod import mailboxes
    boxes = [(r["tenant_id"], c) for r, c in await offload(mailboxes.saved) if c.get("imap_host") or c.get("api")]
    if configured():
        boxes.insert(0, (None, None))
    if not boxes:
        return {"ok": True, "skipped": "imap_not_configured"}
    total: dict = {"ok": True, "mailboxes": len(boxes), "failed_mailboxes": 0}
    for tenant, box in boxes:  # shortcut: one after another; run in parallel above a few hundred mailboxes
        try:
            got = await _poll_one(limit, None, box, tenant)
        except Exception as exc:  # one wrong password must not stop the others
            logger.warning("imap mailbox failed: %s", type(exc).__name__)
            total["failed_mailboxes"] += 1
            continue
        for key, value in got.items():
            if key != "ok":
                total[key] = total.get(key, 0) + value
    return total


async def _poll_one(limit: int, client=None, box: dict | None = None, owner: str | None = None) -> dict:
    from app.integrations.prod.inbound_email import handle_reply
    from app.integrations.prod.unsubscribe import process_unsubscribe

    size = max(1, min(int(limit), 200))
    if box and box.get("api"):
        from app.integrations.prod import mailboxes
        fetched = await asyncio.to_thread(mailboxes.fetch_api, box, size)
    else:
        fetched = await asyncio.to_thread(_fetch_unseen, size, client, box)
    done: list[bytes] = []
    stats = {"fetched": len(fetched), "replies": 0, "bounces": 0, "ignored": 0, "unmatched": 0, "held": 0, "errors": 0}
    for num, raw in fetched:
        try:
            msg = email.message_from_bytes(raw)
            from_email = parseaddr(msg.get("From", ""))[1].strip().lower()
            ok = True
            # A customer's mailbox also holds private mail: touch only what answers something we sent.
            if owner and not _is_dsn(msg) and not await _answers_us(msg, from_email, owner):
                stats["ignored"] += 1
                continue
            if _is_dsn(msg):
                text = raw.decode("utf-8", "replace")
                m = _FAILED.search(text)
                victim = m.group(1).lower() if m else None
                if not _is_hard_bounce(msg, text):
                    stats["ignored"] += 1
                else:
                    tenant = await _bounce_tenant(text, victim) if victim else None
                    if tenant:
                        await process_unsubscribe(tenant, victim, reason="bounce")
                        stats["bounces"] += 1
                    else:
                        stats["unmatched"] += 1
            elif _is_auto(msg):
                stats["ignored"] += 1
                tenants = await _tenants_for(msg, from_email)
                if owner:  # a customer's own mailbox never feeds another customer
                    tenants = [owner]
                if len(tenants) == 1:  # kept on record, and an out-of-office date holds the next follow-up
                    ok = bool((await handle_reply(raw.decode("utf-8", "replace"), tenant_id=tenants[0])).get("ok"))
            else:
                tenants = await _tenants_for(msg, from_email)
                if owner:  # a customer's own mailbox never feeds another customer
                    tenants = [owner]
                if not tenants:
                    stats["unmatched"] += 1
                elif len(tenants) > 1:
                    await _hold_for_admin(raw.decode("utf-8", "replace"), msg, from_email, tenants)
                    stats["held"] += 1
                else:
                    res = await handle_reply(raw.decode("utf-8", "replace"), tenant_id=tenants[0])
                    ok = bool(res.get("ok"))  # failed handling stays UNSEEN; handle_reply dedups on Message-ID
                    stats["replies" if ok else "errors"] += 1
            if ok:  # unmatched mail is marked seen too, else 50 unrelated unread mails block the poller
                done.append(num)
        except Exception:
            logger.warning("imap message failed", exc_info=True)
            stats["errors"] += 1
    if not owner:
        await asyncio.to_thread(_mark_seen, done, client, box)
    return {"ok": True, **stats}
