"""Password-account email verification using short-lived OTP codes, sent through Resend or Amazon SES."""
from __future__ import annotations

from app.services.aio import aexec, to_async
import hashlib
import hmac
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.email_verification")
CODE_TTL_MINUTES = 10
MAX_ATTEMPTS = 5  # enforced by consume_email_verification_attempt in the database
RESEND_COOLDOWN_SECONDS = 60


def _secret() -> str:
    value = (os.getenv("EMAIL_VERIFICATION_SECRET") or os.getenv("LEAD_ENGINE_SERVICE_KEY") or "").strip()
    if not value:
        raise RuntimeError("EMAIL_VERIFICATION_SECRET or LEAD_ENGINE_SERVICE_KEY is required")
    return value


def _hash(email: str, code: str) -> str:
    return hmac.new(_secret().encode(), f"{email.lower()}:{code}".encode(), hashlib.sha256).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _send(to: str, code: str) -> dict:
    html = f"""
    <div style='font-family:Arial,sans-serif;max-width:560px;margin:auto;padding:32px'>
      <h2 style='margin:0 0 12px'>Verify your Acelune email</h2>
      <p>Use this verification code to finish setting up your Acelune account:</p>
      <div style='font-size:32px;font-weight:700;letter-spacing:8px;margin:24px 0'>{code}</div>
      <p>This code expires in {CODE_TTL_MINUTES} minutes. If you did not request this, you can ignore this email.</p>
    </div>
    """
    text = f"Your Acelune verification code is {code}. It expires in {CODE_TTL_MINUTES} minutes."
    subject = "Your Acelune verification code"
    if os.getenv("RESEND_API_KEY"):
        from app.integrations.prod.email_outreach import send_via_resend
        return await send_via_resend(to, subject, html, text)
    from app.integrations.prod.ses_domain import send_via_ses
    return await send_via_ses(to, subject, html, text)


async def issue_code(email: str, purpose: str = "signup") -> dict:
    email = email.strip().lower()
    if not email or "@" not in email:
        raise ValueError("A valid email address is required")
    sb = get_supabase()
    recent = (await aexec(sb.table("email_verification_codes").select("created_at").eq("email", email).eq("purpose", purpose).is_("consumed_at", "null").order("created_at", desc=True).limit(1))).data or []
    if recent:
        try:
            created = datetime.fromisoformat(str(recent[0]["created_at"]).replace("Z", "+00:00"))
            if (_now() - created).total_seconds() < RESEND_COOLDOWN_SECONDS:
                return {"ok": False, "error": "resend_cooldown", "retry_after": max(1, int(RESEND_COOLDOWN_SECONDS - (_now() - created).total_seconds()))}
        except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
        (await aexec(sb.table("email_verification_codes").update({"consumed_at": _now().isoformat()}).eq("email", email).eq("purpose", purpose).is_("consumed_at", "null")))

    code = f"{secrets.randbelow(1_000_000):06d}"
    (await aexec(sb.table("email_verification_codes").insert({
        "email": email,
        "code_hash": _hash(email, code),
        "purpose": purpose,
        "expires_at": (_now() + timedelta(minutes=CODE_TTL_MINUTES)).isoformat(),
    })))
    result = await _send(email, code)
    if not result.get("ok"):
        # Don't leave an unusable code active when the provider rejected the send.
        (await aexec(sb.table("email_verification_codes").update({"consumed_at": _now().isoformat()}).eq("email", email).eq("purpose", purpose).is_("consumed_at", "null")))
        raise RuntimeError(result.get("error") or "Unable to send verification email")
    return {"ok": True, "expires_in": CODE_TTL_MINUTES * 60}


@to_async
def verify_code(email: str, code: str, purpose: str = "signup") -> dict:
    email = email.strip().lower()
    code = code.strip()
    if not (code.isascii() and code.isdigit()) or len(code) != 6:
        return {"ok": False, "error": "invalid_code"}
    sb = get_supabase()
    rows = sb.table("email_verification_codes").select("id,code_hash,expires_at").eq("email", email).eq("purpose", purpose).is_("consumed_at", "null").order("created_at", desc=True).limit(1).execute().data or []
    if not rows:
        return {"ok": False, "error": "code_not_found_or_expired"}
    row = rows[0]
    expires = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
    if expires <= _now():
        return {"ok": False, "error": "code_expired"}
    # Counted before the comparison, so parallel guesses cannot get past MAX_ATTEMPTS.
    if not sb.rpc("consume_email_verification_attempt", {"p_code_id": str(row["id"])}).execute().data:
        return {"ok": False, "error": "too_many_attempts"}
    if not hmac.compare_digest(str(row["code_hash"]), _hash(email, code)):
        return {"ok": False, "error": "invalid_code"}
    used = sb.table("email_verification_codes").update({"consumed_at": _now().isoformat()}).eq("id", row["id"]).is_("consumed_at", "null").execute().data
    return {"ok": True} if used else {"ok": False, "error": "code_not_found_or_expired"}


def open_account(email: str, password: str) -> bool:
    """Create the confirmed login for a proven mailbox. False: a confirmed account exists already and is left as it is.

    An unconfirmed account may have been started by someone else, so the mailbox owner's password replaces its password."""
    admin = get_supabase().auth.admin
    try:
        admin.create_user({"email": email, "password": password, "email_confirm": True})
        return True
    except Exception as exc:
        if getattr(exc, "code", None) not in ("email_exists", "user_already_exists"):
            raise
    # The admin API has no look-up by email; this returns the user and sends nothing.
    user = admin.generate_link({"type": "recovery", "email": email}).user
    if user.email_confirmed_at:
        return False
    admin.update_user_by_id(user.id, {"password": password, "email_confirm": True})
    return True
