"""Tell a person's reply apart from machine mail, and link a reply to the send it answers.

Every inbound message used to be treated as a human reply. An out-of-office stopped the sequence and fired "hot reply" automations;
a delivery-failure notice was filed as a reply and the dead address stayed mailable.
"""
from __future__ import annotations

import re
from email.message import Message
from email.utils import parseaddr
from typing import Optional

HUMAN, AUTO_REPLY, BOUNCE = "human", "auto_reply", "bounce"

_BOUNCE_SENDERS = re.compile(r"^(mailer-daemon|postmaster|mail delivery (sub)?system|mailer_daemon)\b", re.I)
_BOUNCE_SUBJECT = re.compile(
    r"(undeliverable|delivery (status )?notification|delivery has failed|failure notice|returned mail|mail delivery failed|"
    r"could not be delivered|message not delivered|delivery failure|address not found)", re.I)
_AUTO_SUBJECT = re.compile(r"^(auto(matic)?[ -]?reply|out of (the )?office|autoreply|away from (my )?(desk|office)|on vacation|vacation (auto)?reply)\b", re.I)
_AUTO_BODY = re.compile(
    r"(i am (currently )?(out of (the )?office|away|on (vacation|leave|holiday))|i will be (out of (the )?office|away|on (vacation|leave))|"
    r"this is an automat(ic|ed) (reply|response|message)|thank you for your email\.? this mailbox is not monitored|"
    r"do not reply to this (email|message))", re.I)
_HARD = re.compile(r"(\b5\.\d\.\d\b|\b55\d\b|user unknown|no such user|does not exist|mailbox (not found|unavailable)|address (rejected|not found)|"
                   r"recipient (address )?rejected|unknown (user|recipient))", re.I)
_SOFT = re.compile(r"(\b4\.\d\.\d\b|\b45\d\b|mailbox (is )?full|over quota|temporar|try again later|greylist)", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def classify_inbound(msg: Message, body: str = "") -> dict:
    """{'kind': human|auto_reply|bounce, 'bounce_type': hard|soft|None, 'failed_recipient': str|None}."""
    sender = parseaddr(msg.get("From", ""))
    from_name, from_addr = (sender[0] or "").strip(), (sender[1] or "").strip().lower()
    subject = str(msg.get("Subject", "") or "")
    ctype = str(msg.get_content_type() or "").lower()
    auto_submitted = str(msg.get("Auto-Submitted", "") or "").strip().lower()
    precedence = str(msg.get("Precedence", "") or "").strip().lower()
    head = (body or "")[:4000]

    is_dsn = ctype == "multipart/report" or "delivery-status" in str(msg.get("Content-Type", "")).lower()
    if is_dsn or _BOUNCE_SENDERS.match(from_addr.split("@")[0]) or _BOUNCE_SENDERS.match(from_name) \
            or (_BOUNCE_SUBJECT.search(subject) and (from_addr.startswith(("mailer-daemon", "postmaster")) or _HARD.search(head) or _SOFT.search(head))):
        failed = str(msg.get("X-Failed-Recipients", "") or "").strip().lower()
        if not failed:
            m = re.search(r"(?:final-recipient|original-recipient)\s*:\s*(?:rfc822;)?\s*<?([^\s>;]+@[^\s>;]+)", head, re.I) or _EMAIL.search(head)
            failed = (m.group(1) if m and m.groups() else (m.group(0) if m else "")).strip().lower().rstrip(".,;)>")
        hard = bool(_HARD.search(head) or _HARD.search(subject))
        soft = bool(_SOFT.search(head)) and not hard
        return {"kind": BOUNCE, "bounce_type": "soft" if soft else "hard" if hard else "hard", "failed_recipient": failed or None}

    if (auto_submitted and auto_submitted != "no") or precedence in {"auto_reply", "bulk", "junk", "list"} \
            or str(msg.get("X-Autoreply", "") or msg.get("X-Autorespond", "") or "").strip() \
            or _AUTO_SUBJECT.search(subject.strip()) or _AUTO_BODY.search(head[:1500]):
        return {"kind": AUTO_REPLY, "bounce_type": None, "failed_recipient": None}
    return {"kind": HUMAN, "bounce_type": None, "failed_recipient": None}


def referenced_ids(msg: Message) -> list[str]:
    """Message-IDs this message answers (In-Reply-To first, then References, newest last), without angle brackets."""
    out: list[str] = []
    for header in ("In-Reply-To", "References"):
        for mid in re.findall(r"<([^<>\s]+)>", str(msg.get(header, "") or "")):
            if mid not in out:
                out.append(mid)
    return out


def match_send(provider_id: Optional[str], referenced: list[str]) -> bool:
    """Whether a stored email_sends.provider_id is one of the referenced Message-IDs (SES ids appear inside the host part)."""
    pid = str(provider_id or "").strip().strip("<>")
    return bool(pid) and any(pid == r or pid in r or r.startswith(pid) for r in referenced)


_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_RETURN = r"(?:back|return(?:ing)?|returns|out of (?:the )?office|away|until|through|till)"


def ooo_return_date(body: str, today=None):
    """The date an out-of-office says the person is back, or None. Reads "back on December 8", "until 8 Dec", "return 12/08".

    Only dates within the next 60 days are trusted; anything else is more likely a signature or a quoted date."""
    import re
    from datetime import date, timedelta
    today = today or date.today()
    text = (body or "").lower()[:1500]
    candidates = []
    for m in re.finditer(_RETURN + r"[^.\n]{0,40}?\b(?:(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(_MONTHS) + r")[a-z]*|(" + "|".join(_MONTHS) + r")[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?)", text):
        day, mon = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        candidates.append((_MONTHS[mon[:3]], int(day)))
    for m in re.finditer(_RETURN + r"[^.\n]{0,40}?\b(\d{1,2})/(\d{1,2})(?:/\d{2,4})?\b", text):
        candidates.append((int(m.group(1)), int(m.group(2))))  # US order, as LeadX sends to US/CA by default
    for month, day in candidates:
        for year in (today.year, today.year + 1):
            try:
                d = date(year, month, day)
            except ValueError:
                break
            if today <= d <= today + timedelta(days=60):
                return d
    return None
