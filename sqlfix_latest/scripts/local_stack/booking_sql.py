"""Booking pages against the real database. Run: WITH_WORKER=0 stack.sh python scripts/local_stack/booking_sql.py"""
import asyncio
import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("UNSUBSCRIBE_SECRET", "local-booking-check-secret-0000000000")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from bank_sql import sql  # noqa: E402
from e2e_lib import seed_tenant  # noqa: E402

from app.api.prod import booking_pages_api as pages  # noqa: E402
from app.integrations.prod import booking  # noqa: E402


def main() -> None:
    tid = seed_tenant("Booking")["tenant_id"]
    kind = booking.BookingType(title="Intro", hosts=[{"email": "host@example.com"}], hours={str(d): [("09:00", "17:00")] for d in range(7)}).model_dump(mode="json")
    type_id = pages._sb().table("leadx_booking_types").insert({"tenant_id": tid, "settings": kind}).execute().data[0]["id"]
    app = FastAPI()
    app.include_router(pages.router)
    web = TestClient(app)
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date()
    slots = web.get(f"/public/book/{type_id}/slots?first={tomorrow}&days=1").json()["slots"]
    body = {"start": slots[0], "name": "Guest", "email": "guest@example.org"}
    first = web.post(f"/public/book/{type_id}", json=body)
    assert first.status_code == 200, first.text
    assert web.post(f"/public/book/{type_id}", json=body).status_code == 409
    ref, token = first.json()["ref"], first.json()["token"]
    assert sql(f"select count(*) from lead_tasks where tenant_id = '{tid}' and description = 'cal:{ref}'") == "1"
    # The database itself refuses an overlap, whatever the application believes.
    try:
        sql(f"insert into leadx_bookings (tenant_id,type_id,ref,host,starts_at,ends_at,guest_name,guest_email) select tenant_id,type_id,gen_random_uuid(),host,starts_at + interval '10 minutes',ends_at,'x','x@y.z' from leadx_bookings where ref = '{ref}'")
    except AssertionError as exc:
        assert "leadx_bookings_no_overlap" in str(exc)
    else:
        raise AssertionError("overlapping booking was accepted")
    assert web.post(f"/public/booking/{ref}/{token}/reschedule", json={"start": slots[3]}).status_code == 200
    sql(f"update leadx_bookings set created_at = now() - interval '3 days', starts_at = now() + interval '30 minutes', ends_at = now() + interval '1 hour', reminded = '{{}}' where ref = '{ref}'")
    assert asyncio.run(pages.send_reminders()) == 1
    assert asyncio.run(pages.send_reminders()) == 0
    assert sql(f"select reminded from leadx_bookings where ref = '{ref}'") == "{1h}"
    assert web.post(f"/public/booking/{ref}/{token}/cancel").status_code == 200
    assert sql(f"select count(*) from lead_tasks where tenant_id = '{tid}' and description = 'cal:{ref}'") == "0"
    assert web.post(f"/public/book/{type_id}", json={**body, "start": slots[3]}).status_code == 200  # a cancelled time is free again

    # With mail set up the time is only held: the database blocks it, a lapsed hold frees it, and confirming books it.
    links: list[str] = []

    async def ready(_tid):
        return True

    async def send(_tid, _to, _subject, lines, reply_to=None):
        links.extend(x for x in lines if "/book/manage/" in x)
        return True

    pages._mail_ready, pages._send = ready, send
    os.environ.setdefault("PUBLIC_APP_URL", "http://site.local")
    later = {**body, "email": "second@example.org", "start": slots[6]}
    assert web.post(f"/public/book/{type_id}", json=later).json()["pending"] is True
    assert web.post(f"/public/book/{type_id}", json=later).status_code == 409
    sql(f"update leadx_bookings set created_at = now() - interval '31 minutes' where tenant_id = '{tid}' and status = 'pending'")
    assert web.post(f"/public/book/{type_id}", json=later).json()["pending"] is True  # the lapsed hold was let go
    url = links[-1]
    ref, token, code = url.split("/")[-2], url.split("/")[-1].split("?")[0], url.split("confirm=")[1]
    assert web.post(f"/public/booking/{ref}/{token}/confirm", json={"code": code}).status_code == 200
    assert sql(f"select status from leadx_bookings where ref = '{ref}'") == "confirmed"
    assert sql(f"select count(*) from lead_tasks where tenant_id = '{tid}' and description = 'cal:{ref}'") == "1"

    old = f"/public/calendar/{tid.replace('-', '')}-{pages._token(tid, 'feed')}.ics"
    assert web.get(old).status_code == 200
    sql(f"update tenants set booking_feed_version = 1 where id = '{tid}'")
    assert web.get(old).status_code == 404
    print("booking checks passed")


if __name__ == "__main__":
    main()
