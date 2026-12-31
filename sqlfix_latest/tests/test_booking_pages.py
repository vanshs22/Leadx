"""Own booking pages: free times, calendar files, booking through the public routes and reminders."""
import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.prod import booking_api, booking_pages_api as pages
from app.integrations.prod import booking, connectors

UTC = timezone.utc
NOW = datetime(2027, 3, 1, 0, 0, tzinfo=UTC)  # a Monday
TENANT = "00000000-0000-0000-0000-000000000001"


def kind(**extra):
    return booking.BookingType(**{"title": "Intro", "hosts": [{"email": "a@x.com"}], "hours": {"0": [("09:00", "11:00")]}, "notice_hours": 0, **extra})


def times(slots):
    return [s.strftime("%H:%M") for s, _ in slots]


def test_busy_buffer_notice_and_daily_limit():
    nine = NOW.replace(hour=9)
    busy = {"a@x.com": [(nine + timedelta(minutes=30), nine + timedelta(minutes=60))]}
    assert times(booking.free_slots(kind(), busy, {}, NOW, NOW.date(), 1)) == ["09:00", "10:00", "10:30"]
    assert times(booking.free_slots(kind(buffer_minutes=15), busy, {}, NOW, NOW.date(), 1)) == ["10:30"]
    assert times(booking.free_slots(kind(notice_hours=10), {"a@x.com": []}, {}, NOW, NOW.date(), 1)) == ["10:00", "10:30"]
    assert booking.free_slots(kind(daily_limit=1), {"a@x.com": []}, {"a@x.com": [nine]}, NOW, NOW.date(), 1) == []


def test_an_unreadable_calendar_offers_nothing_and_modes_differ():
    hosts = [{"email": "a@x.com"}, {"email": "b@x.com"}]
    busy = {"a@x.com": None, "b@x.com": []}
    assert booking.free_slots(kind(hosts=hosts), busy, {}, NOW, NOW.date(), 1)[0][1] == ["b@x.com"]
    assert booking.free_slots(kind(hosts=hosts, mode="everyone"), busy, {}, NOW, NOW.date(), 1) == []
    assert booking.free_slots(kind(hosts=hosts, mode="first"), busy, {}, NOW, NOW.date(), 1) == []


def test_hours_follow_the_hosts_time_zone_across_the_clock_change():
    k = kind(timezone="America/New_York", days_ahead=60, hours={"0": [("09:00", "09:30")]})
    got = [s for s, _ in booking.free_slots(k, {"a@x.com": []}, {}, NOW, date(2027, 3, 8), 8)]
    assert [s.hour for s in got] == [14, 13]  # the clocks go forward on 14 March


def test_calendar_files_with_repeats_exceptions_and_all_day():
    text = "\r\n".join(["BEGIN:VCALENDAR", "BEGIN:VEVENT", "UID:1", "DTSTART;TZID=Europe/London:20270301T090000", "DURATION:PT1H", "RRULE:FREQ=WEEKLY;COUNT=3",
                        "EXDATE;TZID=Europe/London:20270308T090000", "BEGIN:VALARM", "DURATION:PT5M", "END:VALARM", "END:VEVENT",
                        "BEGIN:VEVENT", "UID:2", "DTSTART;VALUE=DATE:20270302", "END:VEVENT",
                        "BEGIN:VEVENT", "UID:3", "DTSTART:20270303T090000Z", "DTEND:20270303T100000Z", "TRANSP:TRANSPARENT", "END:VEVENT", "END:VCALENDAR"])
    got = booking.busy_from_ics(text, NOW, NOW + timedelta(days=30), "UTC")
    assert [(a.day, a.hour, int((b - a).total_seconds() // 3600)) for a, b in sorted(got)] == [(1, 9, 1), (2, 0, 24), (15, 9, 1)]
    out = booking.ics_calendar([{"uid": "u", "start": NOW, "end": NOW + timedelta(hours=1), "summary": "a, b\nc"}])
    assert "SUMMARY:a\\, b\\nc" in out and booking.busy_from_ics(out, NOW - timedelta(days=1), NOW + timedelta(days=1))


def test_bad_settings_are_refused():
    for bad in ({"timezone": "Mars/Base"}, {"hours": {"0": [("18:00", "09:00")]}}, {"hosts": []}, {"hosts": [{"email": "not-an-address"}]}):
        with pytest.raises(ValueError):
            kind(**bad)


@pytest.fixture()
def site(fake_supabase, monkeypatch):
    monkeypatch.setenv("UNSUBSCRIBE_SECRET", "x" * 40)
    monkeypatch.setenv("PUBLIC_APP_URL", "https://site.example")
    for module in (pages, booking_api):
        monkeypatch.setattr(module, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(connectors, "calendar_rows", lambda tid: [])
    mails, followed = [], []

    async def send(tid, to, subject, lines, reply_to=None):
        mails.append((to, subject, lines))

    async def after(tid, ref, start, name, email):
        followed.append(email)

    async def no_limit(*a, **k):
        return None

    monkeypatch.setattr(pages, "_send", send)
    monkeypatch.setattr(pages, "_after", after)
    monkeypatch.setattr(pages, "check_rate_limit_async", no_limit)
    type_id = "00000000-0000-0000-0000-0000000000aa"
    fake_supabase.store["leadx_booking_types"] = [{"id": type_id, "tenant_id": TENANT, "active": True, "created_at": "2027-01-01",
                                                  "settings": kind(hours={str(d): [("09:00", "17:00")] for d in range(7)}).model_dump(mode="json")}]
    fake_supabase.store["tenants"] = [{"id": TENANT, "status": "active", "name": "Co"}]
    app = FastAPI()
    app.include_router(pages.router)
    return TestClient(app), fake_supabase, type_id, mails, followed


def test_book_move_and_cancel_through_the_public_routes(site):
    web, db, type_id, mails, followed = site
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).date()
    slots = web.get(f"/public/book/{type_id}/slots?first={tomorrow}&days=1").json()["slots"]
    body = {"start": slots[0], "name": "Sam <b>", "email": "sam@guest.com", "timezone": "Europe/London", "answers": {"not asked": "x"}}
    got = web.post(f"/public/book/{type_id}", json=body)
    assert got.status_code == 200, got.text
    ref, token = got.json()["ref"], got.json()["token"]
    assert followed == ["sam@guest.com"] and [m[0] for m in mails] == ["sam@guest.com", "a@x.com"]
    assert any(f"/book/manage/{ref}/{token}" in line for line in mails[0][2]) and db.store["leadx_bookings"][0]["answers"] == {}
    assert "Sam" not in " ".join(mails[0][2])  # anyone can type someone else's address: the guest mail carries nothing typed
    assert web.post(f"/public/book/{type_id}", json=body).status_code == 409  # the same time is gone
    assert web.get(f"/public/booking/{ref}/wrong").status_code == 404
    assert "BEGIN:VEVENT" in web.get(f"/public/booking/{ref}/{token}/invite.ics").text
    assert web.post(f"/public/booking/{ref}/{token}/reschedule", json={"start": slots[2]}).status_code == 200
    assert db.store["leadx_bookings"][0]["starts_at"] == slots[2]
    assert web.post(f"/public/booking/{ref}/{token}/cancel").status_code == 200
    assert db.store["leadx_bookings"][0]["status"] == "cancelled"


def test_a_robot_and_a_time_not_on_offer_are_refused(site):
    web, db, type_id, mails, _ = site
    body = {"start": "2001-01-01T09:00:00Z", "name": "Sam", "email": "sam@guest.com"}
    assert web.post(f"/public/book/{type_id}", json=body).status_code == 409
    assert web.post(f"/public/book/{type_id}", json={**body, "website": "spam"}).status_code == 422
    assert not mails and not db.store.get("leadx_bookings")


def test_a_suspended_workspace_takes_no_bookings(site):
    web, db, type_id, mails, _ = site
    db.store["tenants"][0]["status"] = "suspended"
    assert web.get(f"/public/book/{type_id}").status_code == 404


def test_a_reminder_goes_once(site):
    _, db, type_id, mails, _ = site
    now = datetime.now(UTC)
    db.store["leadx_bookings"] = [{"ref": "r1", "tenant_id": TENANT, "host": "a@x.com", "status": "confirmed", "guest_email": "s@g.com", "guest_name": "S", "guest_tz": "UTC",
                                   "starts_at": (now + timedelta(minutes=30)).isoformat(), "created_at": (now - timedelta(days=3)).isoformat(), "reminded": []}]
    assert asyncio.run(pages.send_reminders(now)) == 1
    assert asyncio.run(pages.send_reminders(now)) == 0
    assert len(mails) == 1


def test_the_calendar_feed_needs_its_own_signature(site):
    web, db, *_ = site
    feed = f"/public/calendar/{TENANT.replace('-', '')}-{pages._token(TENANT, 'feed')}.ics"
    assert "BEGIN:VCALENDAR" in web.get(feed).text
    assert web.get(feed.replace("-", "-0", 1)).status_code == 404 and web.get("/public/calendar/nonsense.ics").status_code == 404


def _start(web, type_id):
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).date()
    return web.get(f"/public/book/{type_id}/slots?first={tomorrow}&days=1").json()["slots"][0]


def test_with_mail_set_up_nothing_happens_until_the_guest_confirms(site, monkeypatch):
    web, db, type_id, mails, followed = site

    async def ready(tid):
        return True

    delivers = [True]

    async def send(tid, to, subject, lines, reply_to=None):
        mails.append((to, subject, lines))
        return delivers[0]

    monkeypatch.setattr(pages, "_mail_ready", ready)
    monkeypatch.setattr(pages, "_send", send)
    body = {"start": _start(web, type_id), "name": "Sam", "email": "sam@guest.com"}
    got = web.post(f"/public/book/{type_id}", json=body).json()
    assert got == {"pending": True, "start": got["start"]} and not followed and [m[0] for m in mails] == ["sam@guest.com"]
    assert web.post(f"/public/book/{type_id}", json=body).status_code == 409  # held
    link = next(x for x in mails[0][2] if "/book/manage/" in x)
    ref, token, code = link.split("/")[-2], link.split("/")[-1].split("?")[0], link.split("confirm=")[1]
    assert web.post(f"/public/booking/{ref}/{token}/confirm", json={"code": "guess"}).status_code == 404
    assert web.post(f"/public/booking/{ref}/{token}/confirm", json={"code": code}).status_code == 200
    assert web.post(f"/public/booking/{ref}/{token}/confirm", json={"code": code}).status_code == 200  # twice is once
    assert followed == ["sam@guest.com"] and [m[0] for m in mails[1:]] == ["sam@guest.com", "a@x.com"]

    # A hold nobody confirms lapses, and then cannot be confirmed any more.
    db.store["leadx_bookings"] = []
    web.post(f"/public/book/{type_id}", json=body)
    held = db.store["leadx_bookings"][0]
    held["created_at"] = (datetime.now(UTC) - timedelta(minutes=31)).isoformat()
    code = pages._token(TENANT, f"confirm:{held['ref']}")
    assert web.post(f"/public/booking/{held['ref']}/{pages._token(TENANT, held['ref'])}/confirm", json={"code": code}).status_code == 409
    assert web.post(f"/public/book/{type_id}", json=body).status_code == 200

    db.store["leadx_bookings"], delivers[0] = [], False
    assert web.post(f"/public/book/{type_id}", json=body).status_code == 503
    assert [r["status"] for r in db.store["leadx_bookings"]] == ["cancelled"]


def test_a_replaced_calendar_address_stops_the_old_one(site, monkeypatch):
    web, db, *_ = site
    monkeypatch.setattr(pages, "assert_tenant_match", lambda *_: None)
    old = f"/public/calendar/{TENANT.replace('-', '')}-{pages._token(TENANT, 'feed')}.ics"
    assert web.get(old).status_code == 200
    asyncio.run(pages.replace_link(TENANT, "feed", ctx=None))
    assert web.get(old).status_code == 404
    assert web.get(f"/public/calendar/{TENANT.replace('-', '')}-{pages.link_token(TENANT, 'feed', 1)}.ics").status_code == 200


def test_a_cancel_that_lost_the_race_changes_nothing(site):
    web, db, type_id, mails, _ = site
    got = web.post(f"/public/book/{type_id}", json={"start": _start(web, type_id), "name": "Sam", "email": "sam@guest.com"}).json()
    stale = [{**db.store["leadx_bookings"][0], "status": "pending"}]  # read before the guest confirmed
    with pytest.raises(pages.HTTPException):
        asyncio.run(pages._cancel(stale))
    assert db.store["leadx_bookings"][0]["status"] == "confirmed" and got["ref"]


def test_full_mailboxes_count_as_no_sender(monkeypatch, fake_supabase):
    from app.integrations.prod import email_outreach, mailboxes
    monkeypatch.setattr(email_outreach, "_sb", lambda: fake_supabase)
    monkeypatch.setattr(mailboxes, "pick", lambda tid, sb=None: (True, None))
    assert asyncio.run(email_outreach.mail_ready(TENANT)) is False
    monkeypatch.setattr(mailboxes, "pick", lambda tid, sb=None: (True, ({}, {})))
    assert asyncio.run(email_outreach.mail_ready(TENANT)) is True


def test_booking_mail_uses_the_platform_sender_when_the_customer_has_none(monkeypatch):
    from app.integrations.prod import email_outreach as mail
    used = []

    async def own_ready(tid):
        return False

    async def own(tid, to, subject, html, text="", **kw):
        used.append("own")
        return {"ok": False, "error": "no_email_provider_configured"}

    async def resend(to, subject, html, text="", **kw):
        used.append("resend")
        return {"ok": True}

    monkeypatch.setattr(mail, "mail_ready", own_ready)
    monkeypatch.setattr(mail, "send_for_tenant", own)
    monkeypatch.setattr(mail, "send_via_resend", resend)
    monkeypatch.setenv("PUBLIC_APP_URL", "https://site.example")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    assert asyncio.run(pages._mail_ready(TENANT)) is False
    assert asyncio.run(pages._send(TENANT, "g@x.com", "s", ["a"])) is False and used == ["own"]
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("RESEND_FROM", "no-reply@site.example")
    used.clear()
    assert asyncio.run(pages._mail_ready(TENANT)) is True
    assert asyncio.run(pages._send(TENANT, "g@x.com", "s", ["a"])) is True and used == ["resend"]


def test_the_platform_sender_is_guarded(monkeypatch):
    """Anyone can make a workspace: what goes out under our name is capped and carries none of its wording in the subject."""
    from app.integrations.prod import email_outreach as mail
    sent, counts = [], {}

    async def own_ready(tid):
        return False

    async def resend(to, subject, html, text="", reply_to=None, **kw):
        sent.append((subject, reply_to))
        return {"ok": True}

    async def limit(identity, action, number, window):
        counts[action] = counts.get(action, 0) + 1
        if counts[action] > 2:
            raise pages.HTTPException(429, "too many")

    async def own(*a, **kw):
        return {"ok": False, "error": "no_email_provider_configured"}

    monkeypatch.setattr(mail, "mail_ready", own_ready)
    monkeypatch.setattr(mail, "send_via_resend", resend)
    monkeypatch.setattr(mail, "send_for_tenant", own)
    monkeypatch.setattr(pages, "check_rate_limit_async", limit)
    monkeypatch.setenv("PUBLIC_APP_URL", "https://site.example")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.delenv("RESEND_FROM", raising=False)
    monkeypatch.delenv("EMAIL_FROM", raising=False)
    assert asyncio.run(pages._mail_ready(TENANT)) is False  # no From address: we cannot send
    monkeypatch.setenv("RESEND_FROM", "Acelune <no-reply@site.example>")
    got = [asyncio.run(pages._send(TENANT, "g@x.com", "Booked: Call +1 555 now", ["a"], reply_to="host@co.com")) for _ in range(3)]
    assert got == [True, True, False]
    assert sent == [("Booked", "host@co.com")] * 2
