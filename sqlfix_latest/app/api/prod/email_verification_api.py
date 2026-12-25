"""Sign-up by emailed code. Public: a new customer has no session yet, so the code is the only proof of who they are.

Both answers are the same whether or not the address has an account; only someone who can read the mailbox learns that."""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.integrations.prod.email_verification import issue_code, open_account, verify_code
from app.integrations.prod.utils import is_valid_email
from app.middleware.rate_limit import check_rate_limit, client_ip
from app.services.aio import offload

# The API hides error texts that mention passwords (app/layers/telemetry.py public_error), so these do not.
logger = logging.getLogger("lead_engine.email_verification")
router = APIRouter(prefix="/auth/email", tags=["email-verification"])


class SendCodeRequest(BaseModel):
    email: str = Field(max_length=254)


class VerifyCodeRequest(SendCodeRequest):
    code: str = Field(max_length=12)
    password: str = Field(max_length=200)


def _email(value: str) -> str:
    email = value.strip().lower()
    if not is_valid_email(email):
        raise HTTPException(400, "That does not look right. Check it and try again.")
    return email


@router.post("/send-code")
async def send_code(body: SendCodeRequest, request: Request):
    email = _email(body.email)
    await offload(check_rate_limit, client_ip(request), "email_verification_send_ip", 20, 3600)
    await offload(check_rate_limit, email, "email_verification_send_email", 5, 3600)
    try:
        return await issue_code(email)
    except Exception as exc:
        logger.error("verification email not sent: %s", exc)
        raise HTTPException(503, "We could not send the code. Try again in a few minutes.") from exc


@router.post("/verify-code")
async def verify_email_code(body: VerifyCodeRequest, request: Request):
    email = _email(body.email)
    # Checked before the code is spent. 72 bytes is the longest password Supabase accepts.
    if len(body.password) < 8 or len(body.password.encode()) > 72:
        raise HTTPException(400, "Use 8 to 72 characters to protect your account")
    await offload(check_rate_limit, client_ip(request), "email_verification_check_ip", 60, 3600)
    result = await verify_code(email, body.code)
    if not result.get("ok"):
        raise HTTPException(400, "That code is wrong or has expired. Check it, or send a new one.")
    try:
        opened = await offload(open_account, email, body.password)
    except Exception as exc:
        if getattr(exc, "code", None) == "weak_password":
            raise HTTPException(400, "That one is too easy to guess. Choose another and send a new code.") from exc
        logger.exception("account not opened after a correct code")
        raise HTTPException(503, "We could not open your account. Send a new code and try again.") from exc
    if not opened:
        raise HTTPException(409, "You already have an account. Sign in, or choose Forgot on the sign-in page.")
    return {"ok": True}
