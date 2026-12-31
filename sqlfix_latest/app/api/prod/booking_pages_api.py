"""Own booking pages: meeting types (customer), the public page a lead books on, and reminders.

A booking does what a Cal.com one does (booking_api._booked): the lead moves forward, its emails stop, the
customer is told. When the workspace can send mail, all of that waits until the guest confirms from their mail;
the time is held for HOLD meanwhile. The database refuses two held or confirmed meetings that overlap for one host.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.api.prod.booking_api import _booked, _sb, webhook_secret
from app.integrations.prod import booking, connectors
from app.middleware.auth import TenantContext, assert_tenant_match, require_admin, require_tenant
from app.middleware.rate_limit import check_rate_limit_async, client_ip
from app.services.aio import aexec

logger = logging.getLogger("lead_engine.booking_pages")
router = APIRouter(tags=["booking pages"])
UTC = timezone.utc
HOLD = timedelta(minutes=30)
_LINK_VERSION = {"feed": "booking_feed_version", "form": "form_link_version"}


def _token(tenant_id: str, what: str) -> str:
    return hmac.new(webhook_secret(tenant_id).encode(), what.encode(), hashlib.sha256).hexdigest()[:32]


def link_token(tenant_id: str, what: str, version: Optional[int]) -> str:
    """The signature in a shared address. Version 0 is what was handed out before addresses could be replaced."""
    return _token(tenant_id, f"{what}:{version}" if version else what)


async def _link_version(tenant_id: str, what: str) -> int:
    column = _LINK_VERSION[what]
    rows = (await aexec(_sb().table("tenants").select(column).eq("id", tenant_id).limit(1))).data or []
    return int((rows[0] if rows else {}).get(column) or 0)


def page_url(path: str) -> str:
    return f"{os.getenv('PUBLIC_APP_URL', '').rstrip('/')}{path}"


def default_page(tenant_id: str) -> str:
    """The first active booking page of a workspace, or "" when there is none or the site address is not set."""
    if not os.getenv("PUBLIC_APP_URL"):
        return ""
    rows = _sb().table("leadx_booking_types").select("id").eq("tenant_id", tenant_id).eq("active", True).order("created_at").limit(1).execute().data or []
    return page_url(f"/book/{rows[0]['id']}") if rows else ""


def _when(start: datetime, tz: str) -> str:
    return start.astimezone(booking.zone(tz)).strftime("%A %d %B %Y, %H:%M %Z")


# ---------------------------------------------------------------------------
# Customer side

@router.get("/crm/{tenant_id}/booking-types")
async def list_types(tenant_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    tid = str(tenant_id)
    rows = (await aexec(_sb().table("leadx_booking_types").select("id,settings,active").eq("tenant_id", tid).order("created_at"))).data or []
    calendars = await asyncio.to_thread(connectors.calendar_rows, tid)
    return {"items": [{"id": r["id"], "active": r["active"], **r["settings"], "path": f"/book/{r['id']}"} for r in rows],
            "calendars": [{"id": c["id"], "name": c.get("connection_name") or c["provider"], "provider": c["provider"], "error": c.get("last_error")} for c in calendars],
            "feed_path": f"/public/calendar/{tenant_id.hex}-{link_token(tid, 'feed', await _link_version(tid, 'feed'))}.ics"}


@router.post("/crm/{tenant_id}/links/{what}/replace")
async def replace_link(tenant_id: UUID, what: str, ctx: TenantContext = Depends(require_admin)):
    """A new calendar address or website form link. The old one stops working."""
    assert_tenant_match(ctx, tenant_id)
    if what not in _LINK_VERSION:
        raise HTTPException(404, "Unknown link")
    tid = str(tenant_id)
    await aexec(_sb().table("tenants").update({_LINK_VERSION[what]: await _link_version(tid, what) + 1}).eq("id", tid))
    return {"ok": True}


@router.post("/crm/{tenant_id}/booking-types")
async def create_type(tenant_id: UUID, body: booking.BookingType, ctx: TenantContext = Depends(require_admin)):
    assert_tenant_match(ctx, tenant_id)
    have = (await aexec(_sb().table("leadx_booking_types").select("id").eq("tenant_id", str(tenant_id)))).data or []
    if len(have) >= 20:
        raise HTTPException(422, "Twenty meeting types at most")
    row = (await aexec(_sb().table("leadx_booking_types").insert({"tenant_id": str(tenant_id), "settings": body.model_dump(mode="json")}))).data[0]
    return {"id": row["id"], "path": f"/book/{row['id']}"}


class TypeChange(BaseModel):
    active: Optional[bool] = None
    settings: Optional[booking.BookingType] = None


@router.patch("/crm/{tenant_id}/booking-types/{type_id}")
async def change_type(tenant_id: UUID, type_id: UUID, body: TypeChange, ctx: TenantContext = Depends(require_admin)):
    assert_tenant_match(ctx, tenant_id)
    change = {}
    if body.active is not None:
        change["active"] = body.active
    if body.settings:
        change["settings"] = body.settings.model_dump(mode="json")
    if change:
        rows = (await aexec(_sb().table("leadx_booking_types").update(change).eq("id", str(type_id)).eq("tenant_id", str(tenant_id)))).data
        if not rows:
            raise HTTPException(404, "Meeting type not found")
    return {"ok": True}


@router.post("/crm/{tenant_id}/bookings/{ref}/{action}")
async def manage_booking(tenant_id: UUID, ref: UUID, action: str, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    rows = await _meeting(str(ref))
    if not rows or rows[0]["tenant_id"] != str(tenant_id):
        raise HTTPException(404, "Booking not found")
    if action == "cancel":
        await _cancel(rows)
    elif action == "no-show":
        await aexec(_sb().table("leadx_bookings").update({"status": "no_show"}).eq("ref", str(ref)).eq("tenant_id", str(tenant_id)))
    else:
        raise HTTPException(404, "Unknown action")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Availability and the meeting itself

async def _type(type_id: str) -> tuple[dict, booking.BookingType]:
    rows = (await aexec(_sb().table("leadx_booking_types").select("id,tenant_id,settings,active").eq("id", type_id).limit(1))).data or []
    if not rows or not rows[0]["active"]:
        raise HTTPException(404, "This booking page does not exist or is switched off")
    owner = (await aexec(_sb().table("tenants").select("status").eq("id", rows[0]["tenant_id"]).limit(1))).data or []
    if not owner or owner[0].get("status") != "active":
        raise HTTPException(404, "This booking page does not exist or is switched off")
    return rows[0], booking.BookingType(**rows[0]["settings"])


def _held_since() -> str:
    """A pending booking made before this moment has lapsed."""
    return (datetime.now(UTC) - HOLD).isoformat()


async def _availability(tenant_id: str, kind: booking.BookingType, first: date, days: int, but: str = ""):
    start = datetime.combine(first, datetime.min.time(), tzinfo=UTC) - timedelta(days=1)
    end = start + timedelta(days=days + 3)
    # A hold nobody confirmed in time is let go before the times are counted.
    await aexec(_sb().table("leadx_bookings").update({"status": "cancelled"}).eq("tenant_id", tenant_id).eq("status", "pending").lt("created_at", _held_since()))
    ours = (await aexec(_sb().table("leadx_bookings").select("ref,host,starts_at,ends_at").eq("tenant_id", tenant_id).in_("status", ["confirmed", "pending"])
                        .gte("starts_at", start.isoformat()).lte("starts_at", end.isoformat()).limit(1000))).data or []
    calendars = await asyncio.to_thread(connectors.calendar_rows, tenant_id)

    async def read(row: dict):
        try:
            got = await asyncio.to_thread(connectors.calendar_busy, row, start, end, kind.timezone)
            if row.get("last_error"):
                await aexec(_sb().table("integration_connections").update({"last_error": None}).eq("id", row["id"]))
            return got
        except Exception as exc:
            logger.warning("calendar unreadable provider=%s: %s", row.get("provider"), type(exc).__name__)
            await aexec(_sb().table("integration_connections").update({"last_error": "Could not read this calendar; its times are not offered"}).eq("id", row["id"]))
            return None

    wanted = {}
    for host in kind.hosts:  # one host and no choice made: every connected calendar is theirs
        wanted[host.email] = [c for c in calendars if str(c["id"]) == host.connection_id] if host.connection_id else (calendars if len(kind.hosts) == 1 else [])
    needed = {str(c["id"]): c for rows in wanted.values() for c in rows}
    read_all = dict(zip(needed, await asyncio.gather(*(read(c) for c in needed.values()))))
    busy, booked = {}, {}
    for host in kind.hosts:
        mine = [r for r in ours if r["host"] == host.email and r["ref"] != but]
        spans = [read_all[str(c["id"])] for c in wanted[host.email]]
        times = [(datetime.fromisoformat(r["starts_at"]), datetime.fromisoformat(r["ends_at"])) for r in mine]
        busy[host.email] = None if any(s is None for s in spans) else times + [x for s in spans for x in s]
        booked[host.email] = [a for a, _ in times]
    return busy, booked, calendars


async def _slot(tenant_id: str, kind: booking.BookingType, start: datetime, but: str = ""):
    """(hosts free at that start, bookings per host, calendars). 409 when the time is not on offer."""
    busy, booked, calendars = await _availability(tenant_id, kind, start.astimezone(booking.zone(kind.timezone)).date(), 1, but)
    offered = dict(booking.free_slots(kind, busy, booked, datetime.now(UTC), start.astimezone(booking.zone(kind.timezone)).date(), 1))
    if start not in offered:
        raise HTTPException(409, "That time is no longer free. Please pick another.")
    return offered[start], booked, calendars


def _write_target(kind: booking.BookingType, host: str, calendars: list[dict]) -> Optional[dict]:
    chosen = next((h.connection_id for h in kind.hosts if h.email == host), None)
    mine = [c for c in calendars if str(c["id"]) == chosen] if chosen else (calendars if len(kind.hosts) == 1 else [])
    return next((c for c in mine if c["provider"] != "ics"), None)  # a calendar link can only be read


async def _lead_owner(tenant_id: str, email: str) -> set[str]:
    """Addresses of the teammates who already own a lead with this guest address."""
    from app.api.prod.booking_api import _assignments
    ids = [a["id"] for a in await _assignments(tenant_id, email)]
    if not ids:
        return set()
    owners = {str(r["assigned_to"]) for r in (await aexec(_sb().table("lead_assignments").select("assigned_to").in_("id", ids))).data or [] if r.get("assigned_to")}
    members = (await aexec(_sb().table("tenant_members").select("auth_user_id,email").eq("tenant_id", tenant_id))).data or []
    return owners | {str(m.get("email") or "").lower() for m in members if str(m.get("auth_user_id")) in owners}


PLATFORM_MAILS_A_DAY = 100  # per workspace without a sender of its own; a booking is three to five of them


def _platform_sender() -> bool:
    return bool(os.getenv("RESEND_API_KEY") and (os.getenv("RESEND_FROM") or os.getenv("EMAIL_FROM")))


async def _send(tenant_id: str, to: str, subject: str, lines: list[str], reply_to: Optional[str] = None) -> bool:
    from app.integrations.prod import email_outreach as mail
    message = (" ".join(subject.split())[:180], "".join(f"<p>{html.escape(x)}</p>" for x in lines), "\n\n".join(lines))
    try:
        # A booking mail answers what someone just did, so like sign-up codes it may go by the platform's Resend key
        # when the customer has no sender of their own. Outreach never does.
        if _platform_sender() and not await mail.mail_ready(tenant_id):
            # Anyone can make a workspace, so under our name its wording stays out of the subject, and there is a ceiling.
            await check_rate_limit_async(tenant_id, "booking_platform_mail", PLATFORM_MAILS_A_DAY, 86_400)
            got = await mail.send_via_resend(to, message[0].split(":")[0], *message[1:], reply_to=reply_to)
        else:
            got = await mail.send_for_tenant(tenant_id, to, *message)
    except Exception as exc:  # a confirmed meeting stands; the page already showed the guest the same details
        logger.warning("booking mail not sent: %s", type(exc).__name__)
        return False
    return bool(got.get("ok") or got.get("uncertain"))


async def _mail_ready(tenant_id: str) -> bool:
    """Whether a confirmation link can reach the guest at all."""
    from app.integrations.prod.email_outreach import mail_ready
    return bool(os.getenv("PUBLIC_APP_URL")) and (_platform_sender() or await mail_ready(tenant_id))


def _links(tenant_id: str, ref: str) -> list[str]:
    base = page_url(f"/book/manage/{ref}/{_token(tenant_id, ref)}")
    return [f"Change or cancel: {base}", f"Add to your calendar: {page_url(f'/backend/public/booking/{ref}/{_token(tenant_id, ref)}/invite.ics')}"]


async def _meeting(ref: str) -> list[dict]:
    return (await aexec(_sb().table("leadx_bookings").select("*").eq("ref", ref).order("host"))).data or []


async def _after(tenant_id: str, ref: str, start: datetime, name: str, email: str) -> None:
    try:
        await _booked(tenant_id, ref, "", {"startTime": start.isoformat(), "attendees": [{"email": email, "name": name}]})
        from app.integrations.prod.notifications import notify_sync
        await asyncio.to_thread(notify_sync, tenant_id=tenant_id, kind="meeting_booked", title="Call booked", body=f"{name} <{email}> at {start.isoformat()}", link="/calendar")
    except Exception as exc:
        logger.warning("booking follow-up failed: %s", type(exc).__name__)


async def _add_event(tenant_id: str, kind: booking.BookingType, rows: list[dict], calendars: list[dict]) -> Optional[str]:
    """Write the meeting into the first host's calendar. Returns the video link, if one was made."""
    first = rows[0]
    target = _write_target(kind, first["host"], calendars)
    if not target:
        return None
    event = {"uid": first["ref"], "start": datetime.fromisoformat(first["starts_at"]), "end": datetime.fromisoformat(first["ends_at"]),
             "summary": f"{kind.title}: {first['guest_name']}", "location": "" if kind.location in ("meet", "teams") else kind.location,
             "description": "\n".join([f"{first['guest_name']} <{first['guest_email']}>", *(f"{q}: {a}" for q, a in first["answers"].items())])}
    try:
        made = await asyncio.to_thread(connectors.calendar_add, target, event, kind.location)
    except Exception as exc:
        logger.warning("calendar write failed provider=%s: %s", target.get("provider"), type(exc).__name__)
        return None
    if made:
        await aexec(_sb().table("leadx_bookings").update({"external": {**made, "connection_id": target["id"]}}).eq("ref", first["ref"]).eq("host", first["host"]))
    return made.get("join_url")


async def _remove_event(tenant_id: str, rows: list[dict]) -> None:
    calendars = {str(c["id"]): c for c in await asyncio.to_thread(connectors.calendar_rows, tenant_id)}
    for row in rows:
        ext = row.get("external") or {}
        if ext.get("id") and str(ext.get("connection_id")) in calendars:
            try:
                await asyncio.to_thread(connectors.calendar_remove, calendars[str(ext["connection_id"])], ext["id"])
            except Exception as exc:
                logger.warning("calendar delete failed: %s", type(exc).__name__)


async def _cancel(rows: list[dict]) -> None:
    first, tid = rows[0], rows[0]["tenant_id"]
    if first["status"] not in ("confirmed", "pending"):
        return
    changed = (await aexec(_sb().table("leadx_bookings").update({"status": "cancelled"}).eq("ref", first["ref"]).eq("status", first["status"]))).data
    if not changed:  # confirmed or cancelled while we looked
        raise HTTPException(409, "This booking just changed. Please reload the page.")
    if first["status"] == "pending":  # nothing was written or told yet
        return
    await aexec(_sb().table("lead_tasks").delete().eq("tenant_id", tid).eq("description", f"cal:{first['ref']}"))
    await _remove_event(tid, rows)
    when = _when(datetime.fromisoformat(first["starts_at"]), first["guest_tz"])
    for to in [first["guest_email"], *(r["host"] for r in rows)]:
        who = "" if to == first["guest_email"] else f" with {first['guest_name']}"
        await _send(tid, to, "Meeting cancelled", [f"The meeting on {when}{who} is cancelled."], reply_to=first["host"] if not who else None)


# ---------------------------------------------------------------------------
# Public page. Anyone can reach these: limited per address, and nothing about other guests is returned.

async def _limit(request: Request, action: str, number: int, identity: str = "") -> None:
    await check_rate_limit_async(identity or client_ip(request), action, number, 3600)


@router.get("/public/book/{type_id}")
async def public_type(type_id: UUID, request: Request):
    await _limit(request, "book_view", 300)
    row, kind = await _type(str(type_id))
    company = (await aexec(_sb().table("tenants").select("name").eq("id", row["tenant_id"]).limit(1))).data or []
    location = {"meet": "Google Meet", "teams": "Microsoft Teams"}.get(kind.location, kind.location)
    return {"title": kind.title, "description": kind.description, "minutes": kind.minutes, "questions": kind.questions, "color": kind.color,
            "timezone": kind.timezone, "location": location, "days_ahead": kind.days_ahead, "company": company[0].get("name") if company else ""}


@router.get("/public/book/{type_id}/slots")
async def public_slots(type_id: UUID, request: Request, first: date, days: int = 7):
    await _limit(request, "book_slots", 120)
    row, kind = await _type(str(type_id))
    days = min(max(days, 1), 14)
    today = datetime.now(booking.zone(kind.timezone)).date()
    first = min(max(first, today), today + timedelta(days=kind.days_ahead))
    busy, booked, _ = await _availability(row["tenant_id"], kind, first, days)
    return {"slots": [start.isoformat() for start, _ in booking.free_slots(kind, busy, booked, datetime.now(UTC), first, days)]}


class Booking(BaseModel):
    start: datetime
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=200, pattern=r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+$")
    timezone: str = Field(default="UTC", max_length=60)
    answers: dict[str, str] = Field(default_factory=dict)
    website: str = Field(default="", max_length=200)  # a field people do not see; only a robot fills it


def _aware(value: datetime) -> datetime:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)


@router.post("/public/book/{type_id}")
async def public_book(type_id: UUID, body: Booking, request: Request):
    await _limit(request, "book", 10)
    row, kind = await _type(str(type_id))
    tid, start, email = row["tenant_id"], _aware(body.start), body.email.strip().lower()
    if body.website:
        raise HTTPException(422, "Could not book")
    # A booking sends mail to the address given, so both the address and the page have a ceiling.
    await _limit(request, "book_email", 3, hashlib.sha256(email.encode()).hexdigest())
    await _limit(request, "book_page", 60, str(type_id))
    free, booked, calendars = await _slot(tid, kind, start)
    if kind.mode == "everyone":
        hosts = [h.email for h in kind.hosts]
    elif kind.mode == "first":
        hosts = [kind.hosts[0].email]
    else:
        owners = await _lead_owner(tid, email)
        hosts = [min(free, key=lambda h: (h.lower() not in owners, len(booked.get(h, []))))]
    ref, name = str(uuid.uuid4()), " ".join(body.name.split())
    answers = {q: body.answers[q][:500] for q in kind.questions if body.answers.get(q)}
    ask = await _mail_ready(tid)
    rows = [{"tenant_id": tid, "type_id": row["id"], "ref": ref, "host": h, "starts_at": start.isoformat(), "ends_at": (start + timedelta(minutes=kind.minutes)).isoformat(),
             "guest_name": name, "guest_email": email, "guest_tz": booking.zone(body.timezone).key, "answers": answers,
             "status": "pending" if ask else "confirmed", "created_at": datetime.now(UTC).isoformat()} for h in hosts]
    try:
        await aexec(_sb().table("leadx_bookings").insert(rows))
    except Exception as exc:
        if getattr(exc, "code", "") == "23P01":  # someone took it between the page and the click
            raise HTTPException(409, "That time is no longer free. Please pick another.") from None
        raise
    if not ask:
        return await _finish(tid, kind, rows, calendars)
    # No token in this answer: only the mail can confirm, so the address has to be the guest's.
    link = page_url(f"/book/manage/{ref}/{_token(tid, ref)}?confirm={_token(tid, f'confirm:{ref}')}")
    if not await _send(tid, email, f"Confirm your meeting: {kind.title}", ["Hello,", f"Please confirm your meeting on {_when(start, body.timezone)} within 30 minutes:", link,
                                                                          "If you did not ask for this meeting, ignore this mail."], reply_to=hosts[0]):
        await aexec(_sb().table("leadx_bookings").update({"status": "cancelled"}).eq("ref", ref))
        raise HTTPException(503, "We could not send the confirmation mail. Please check your address and try again.")
    return {"pending": True, "start": start.isoformat()}


async def _finish(tid: str, kind: booking.BookingType, rows: list[dict], calendars: list[dict]) -> dict:
    """What a confirmed meeting sets off: the calendar event, the lead, and the mails."""
    first = rows[0]
    ref, name, email, answers, hosts = first["ref"], first["guest_name"], first["guest_email"], first["answers"], [r["host"] for r in rows]
    start = datetime.fromisoformat(first["starts_at"])
    join = await _add_event(tid, kind, rows, calendars)
    await _after(tid, ref, start, name, email)
    where = join or {"meet": "", "teams": ""}.get(kind.location, kind.location)
    await _send(tid, email, f"Booked: {kind.title}", ["Hello,", f"Your meeting is booked for {_when(start, first['guest_tz'])}.",
                                                     *([f"Where: {where}"] if where else []), *_links(tid, ref)], reply_to=hosts[0])
    for host in hosts:
        await _send(tid, host, f"New booking: {kind.title}", [f"{name} <{email}> booked {_when(start, kind.timezone)}.", *(f"{q}: {a}" for q, a in answers.items())])
    return {"ref": ref, "token": _token(tid, ref), "join_url": join, "start": start.isoformat()}


class Confirm(BaseModel):
    code: str = Field(max_length=64)


@router.post("/public/booking/{ref}/{token}/confirm")
async def public_confirm(ref: UUID, token: str, body: Confirm, request: Request):
    """A button on the page, not the link itself: mail scanners open links."""
    await _limit(request, "book_change", 20)
    rows = await _mine(ref, token)
    tid = rows[0]["tenant_id"]
    if not hmac.compare_digest(_token(tid, f"confirm:{ref}").encode(), body.code.encode()):
        raise HTTPException(404, "Booking not found")
    row, kind = await _type(rows[0]["type_id"])
    held = (await aexec(_sb().table("leadx_bookings").update({"status": "confirmed"}).eq("ref", str(ref)).eq("status", "pending")
                        .gte("created_at", _held_since()))).data or []
    if held:
        calendars = await asyncio.to_thread(connectors.calendar_rows, tid)
        order = [h.email for h in kind.hosts]  # the calendar event goes to the first of them
        await _finish(tid, kind, sorted(held, key=lambda r: order.index(r["host"]) if r["host"] in order else len(order)), calendars)
    elif (await _mine(ref, token))[0]["status"] != "confirmed":  # read again: a second click may have got there first
        raise HTTPException(409, "This hold has ended. Please book the time again.")
    return {"ok": True}


async def _mine(ref: UUID, token: str) -> list[dict]:
    rows = await _meeting(str(ref))
    if not rows or not hmac.compare_digest(_token(rows[0]["tenant_id"], str(ref)).encode(), token.encode()):
        raise HTTPException(404, "Booking not found")
    return rows


@router.get("/public/booking/{ref}/{token}")
async def public_booking(ref: UUID, token: str, request: Request):
    await _limit(request, "book_view", 300)
    rows = await _mine(ref, token)
    first = rows[0]
    kind = (await aexec(_sb().table("leadx_booking_types").select("id,settings").eq("id", first["type_id"]).limit(1))).data[0]
    return {"type_id": kind["id"], "title": kind["settings"].get("title"), "start": first["starts_at"], "status": first["status"], "timezone": first["guest_tz"]}


@router.post("/public/booking/{ref}/{token}/cancel")
async def public_cancel(ref: UUID, token: str, request: Request):
    await _limit(request, "book_change", 20)
    await _cancel(await _mine(ref, token))
    return {"ok": True}


class Move(BaseModel):
    start: datetime


@router.post("/public/booking/{ref}/{token}/reschedule")
async def public_reschedule(ref: UUID, token: str, body: Move, request: Request):
    await _limit(request, "book_change", 20)
    rows = await _mine(ref, token)
    first = rows[0]
    if first["status"] != "confirmed":
        raise HTTPException(409, "This meeting is not active")
    row, kind = await _type(first["type_id"])
    tid, start = row["tenant_id"], _aware(body.start)
    free, _, calendars = await _slot(tid, kind, start, but=str(ref))
    if not {r["host"] for r in rows} <= set(free):
        raise HTTPException(409, "That time is no longer free. Please pick another.")
    change = {"starts_at": start.isoformat(), "ends_at": (start + timedelta(minutes=kind.minutes)).isoformat(), "reminded": [], "external": {}}
    try:
        await aexec(_sb().table("leadx_bookings").update(change).eq("ref", str(ref)))
    except Exception as exc:
        if getattr(exc, "code", "") == "23P01":
            raise HTTPException(409, "That time is no longer free. Please pick another.") from None
        raise
    await _remove_event(tid, rows)
    await _add_event(tid, kind, [{**r, **change} for r in rows], calendars)
    await _after(tid, str(ref), start, first["guest_name"], first["guest_email"])
    for to in [first["guest_email"], *(r["host"] for r in rows)]:
        await _send(tid, to, f"Moved: {kind.title}", [f"The meeting is now {_when(start, first['guest_tz'])}.", *(_links(tid, str(ref)) if to == first["guest_email"] else [])], reply_to=first["host"] if to == first["guest_email"] else None)
    return {"ok": True, "start": start.isoformat()}


def _ics(rows: list[dict], titles: dict) -> Response:
    events = [{"uid": r["ref"], "start": datetime.fromisoformat(r["starts_at"]), "end": datetime.fromisoformat(r["ends_at"]),
               "summary": f"{titles.get(r['type_id'], 'Meeting')}: {r['guest_name']}", "description": r["guest_email"]}
              for r in {r["ref"]: r for r in rows}.values()]
    return Response(booking.ics_calendar(events), media_type="text/calendar; charset=utf-8")


async def _titles(tenant_id: str) -> dict:
    rows = (await aexec(_sb().table("leadx_booking_types").select("id,settings").eq("tenant_id", tenant_id))).data or []
    return {r["id"]: r["settings"].get("title") for r in rows}


@router.get("/public/booking/{ref}/{token}/invite.ics")
async def public_invite(ref: UUID, token: str, request: Request):
    await _limit(request, "book_view", 300)
    rows = await _mine(ref, token)
    return _ics([r for r in rows if r["status"] == "confirmed"], await _titles(rows[0]["tenant_id"]))


@router.get("/public/calendar/{token}.ics")
async def public_feed(token: str, request: Request):
    """Every booking of a workspace, for any calendar program that can subscribe to an address.

    The token names the workspace and signs it: calendar programs cannot sign in.
    """
    await _limit(request, "book_feed", 300)
    workspace, _, signature = token.partition("-")
    try:
        tid = str(UUID(hex=workspace))
    except ValueError:
        raise HTTPException(404, "Not found") from None
    if not hmac.compare_digest(link_token(tid, "feed", await _link_version(tid, "feed")).encode(), signature.encode()):
        raise HTTPException(404, "Not found")
    since = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    rows = (await aexec(_sb().table("leadx_bookings").select("ref,type_id,starts_at,ends_at,guest_name,guest_email").eq("tenant_id", tid)
                        .eq("status", "confirmed").gte("starts_at", since).order("starts_at").limit(1000))).data or []
    return _ics(rows, await _titles(tid))


# ---------------------------------------------------------------------------

async def send_reminders(now: Optional[datetime] = None) -> int:
    """A mail to the guest a day and an hour before. Marked first, so a crash never sends one twice."""
    now = now or datetime.now(UTC)
    rows = (await aexec(_sb().table("leadx_bookings").select("ref,tenant_id,host,starts_at,created_at,guest_name,guest_email,guest_tz,reminded").eq("status", "confirmed")
                        .gte("starts_at", now.isoformat()).lte("starts_at", (now + timedelta(hours=24)).isoformat()).limit(1000))).data or []
    sent = 0
    for row in {r["ref"]: r for r in rows}.values():
        start = datetime.fromisoformat(row["starts_at"])
        kind = "1h" if start - now <= timedelta(hours=1) else "24h"
        if kind in (row.get("reminded") or []):
            continue
        marked = await aexec(_sb().table("leadx_bookings").update({"reminded": [*(row.get("reminded") or []), kind]})
                             .eq("ref", row["ref"]).not_.contains("reminded", [kind]))
        if not marked.data:  # another worker took it
            continue
        if kind == "24h" and row.get("created_at") and start - datetime.fromisoformat(row["created_at"]) < timedelta(hours=24):
            continue  # they booked less than a day ahead and have just had the confirmation
        await _send(row["tenant_id"], row["guest_email"], "Reminder: your meeting", [f"Your meeting is on {_when(start, row['guest_tz'])}.", *_links(row["tenant_id"], row["ref"])], reply_to=row["host"])
        sent += 1
    return sent
