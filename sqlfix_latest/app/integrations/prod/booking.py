"""Own booking pages: which times are free, and reading and writing calendar files.

Calls to Google, Microsoft and CalDAV live in connectors.py. A calendar that cannot be read makes its owner
unavailable: offering a time that may be taken is worse than offering none.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.rrule import rrulestr
from pydantic import BaseModel, Field, field_validator

UTC = timezone.utc
Interval = tuple[datetime, datetime]
# Outlook writes Windows zone names into calendar files.
_WINDOWS = {"eastern standard time": "America/New_York", "central standard time": "America/Chicago", "mountain standard time": "America/Denver",
            "pacific standard time": "America/Los_Angeles", "gmt standard time": "Europe/London", "india standard time": "Asia/Kolkata",
            "w. europe standard time": "Europe/Berlin", "romance standard time": "Europe/Paris", "aus eastern standard time": "Australia/Sydney"}


def zone(name: str, fallback: str = "UTC") -> ZoneInfo:
    try:
        return ZoneInfo(_WINDOWS.get(str(name).strip('"').lower(), str(name).strip('"')))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ZoneInfo(fallback)


class Host(BaseModel):
    email: str = Field(min_length=3, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    name: str = Field(default="", max_length=80)
    connection_id: Optional[str] = None


class BookingType(BaseModel):
    title: str = Field(min_length=2, max_length=80)
    description: str = Field(default="", max_length=600)
    minutes: int = Field(default=30, ge=10, le=240)
    buffer_minutes: int = Field(default=0, ge=0, le=120)
    notice_hours: int = Field(default=4, ge=0, le=336)
    days_ahead: int = Field(default=30, ge=1, le=180)
    daily_limit: int = Field(default=8, ge=1, le=50)
    timezone: str = "UTC"
    hours: dict[str, list[tuple[str, str]]] = Field(default_factory=lambda: {str(d): [("09:00", "17:00")] for d in range(5)})
    questions: list[str] = Field(default_factory=list, max_length=6)
    hosts: list[Host] = Field(min_length=1, max_length=10)
    mode: str = Field(default="round_robin", pattern="^(round_robin|everyone|first)$")
    location: str = Field(default="", max_length=200)  # "meet", "teams", or words: a phone number, an address
    color: str = Field(default="#111111", pattern=r"^#[0-9a-fA-F]{6}$")

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise ValueError("unknown time zone") from None
        return value

    @field_validator("hours")
    @classmethod
    def real_hours(cls, value: dict) -> dict:
        for day, spans in value.items():
            if day not in "0123456" or len(spans) > 4:
                raise ValueError("hours are keyed 0 (Monday) to 6, four spans a day at most")
            for a, b in spans:
                if not (re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", a) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", b) and a < b):
                    raise ValueError("each span is HH:MM to a later HH:MM")
        return value


def overlaps(start: datetime, end: datetime, busy: list[Interval]) -> bool:
    return any(a < end and b > start for a, b in busy)


def free_slots(kind: BookingType, busy: dict[str, Optional[list[Interval]]], booked: dict[str, list[datetime]],
               now: datetime, first: date, days: int) -> list[tuple[datetime, list[str]]]:
    """(start in UTC, hosts free then). busy[host] None means their calendar could not be read."""
    tz, length, gap = ZoneInfo(kind.timezone), timedelta(minutes=kind.minutes), timedelta(minutes=kind.buffer_minutes)
    local_now = now.astimezone(tz)
    last = local_now.date() + timedelta(days=kind.days_ahead)
    out: list[tuple[datetime, list[str]]] = []
    for offset in range(days):
        day = first + timedelta(days=offset)
        if day < local_now.date() or day > last:
            continue
        taken = {h: sum(1 for s in booked.get(h, []) if s.astimezone(tz).date() == day) for h in busy}
        for a, b in kind.hours.get(str(day.weekday()), []):
            start = datetime.combine(day, time.fromisoformat(a), tzinfo=tz).astimezone(UTC)
            close = datetime.combine(day, time.fromisoformat(b), tzinfo=tz).astimezone(UTC)
            while start + length <= close:
                if start >= now + timedelta(hours=kind.notice_hours):
                    free = [h.email for h in kind.hosts if busy.get(h.email) is not None and taken.get(h.email, 0) < kind.daily_limit
                            and not overlaps(start - gap, start + length + gap, busy[h.email])]
                    wanted = {"everyone": len(free) == len(kind.hosts), "first": kind.hosts[0].email in free}.get(kind.mode, bool(free))
                    if wanted:
                        out.append((start, free))
                start += length
    return out


# ---------------------------------------------------------------------------
# Calendar files (RFC 5545), only what availability and invites need.

def _value(line: str) -> tuple[str, dict, str]:
    head, _, value = line.partition(":")
    name, *params = head.split(";")
    return name.upper(), dict(p.split("=", 1) for p in params if "=" in p), value


def _when(value: str, params: dict, default: ZoneInfo) -> tuple[datetime, bool]:
    if len(value) == 8:  # a whole day
        return datetime.strptime(value, "%Y%m%d").replace(tzinfo=default), True
    stamp = datetime.strptime(value.rstrip("Z")[:15], "%Y%m%dT%H%M%S")
    return stamp.replace(tzinfo=UTC if value.endswith("Z") else zone(params.get("TZID", ""), default.key)), False


def _events(text: str) -> list[dict]:
    events, current, depth = [], None, 0
    for line in re.sub(r"\r?\n[ \t]", "", text or "").splitlines():
        if line == "BEGIN:VEVENT":
            current, depth = {"EXDATE": []}, 0
        elif current is None:
            continue
        elif line.startswith("BEGIN:"):
            depth += 1  # an alarm inside the event has its own DURATION
        elif line == "END:VEVENT":
            events.append(current)
            current = None
        elif line.startswith("END:"):
            depth -= 1
        elif not depth:
            name, params, value = _value(line)
            if name == "EXDATE":
                current["EXDATE"] += [(v, params) for v in value.split(",")]
            elif name:
                current[name] = (value, params)
    return events


def busy_from_ics(text: str, start: datetime, end: datetime, default_tz: str = "UTC") -> list[Interval]:
    """Times taken between start and end, repeats included."""
    tz = zone(default_tz)
    events, out = _events(text), []
    moved: dict[str, set[datetime]] = {}
    for e in events:  # a changed instance replaces the one the rule would give
        if "RECURRENCE-ID" in e and "UID" in e:
            moved.setdefault(e["UID"][0], set()).add(_when(e["RECURRENCE-ID"][0], e["RECURRENCE-ID"][1], tz)[0])
    for e in events:
        if "DTSTART" not in e or e.get("STATUS", ("",))[0] == "CANCELLED" or e.get("TRANSP", ("",))[0] == "TRANSPARENT":
            continue
        try:
            first, whole = _when(*e["DTSTART"], tz)
            if "DTEND" in e:
                length = _when(*e["DTEND"], tz)[0] - first
            elif m := re.fullmatch(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?)?", e.get("DURATION", ("",))[0]):
                w, d, h, minutes = (int(x or 0) for x in m.groups())
                length = timedelta(weeks=w, days=d, hours=h, minutes=minutes)
            else:
                length = timedelta(days=1) if whole else timedelta()
            if "RRULE" in e and "RECURRENCE-ID" not in e:
                rule = re.sub(r"UNTIL=(\d{8})(T\d{6})?Z?", lambda m: f"UNTIL={m[1]}{m[2] or 'T235959'}Z", e["RRULE"][0])
                if re.search(r"FREQ=(SECONDLY|MINUTELY)", rule):
                    continue
                skip = {_when(v, p, tz)[0] for v, p in e["EXDATE"]} | moved.get(e.get("UID", ("",))[0], set())
                starts = [s for s in rrulestr(rule, dtstart=first).between(start - length, end, inc=True) if s not in skip]
            else:
                starts = [first]
        except (ValueError, TypeError, OverflowError):
            continue  # one broken entry does not hide the rest
        out += [(s.astimezone(UTC), (s + length).astimezone(UTC)) for s in starts if s < end and s + length > start and length]
    return out


def _text(value: str) -> str:
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def ics_calendar(events: list[dict]) -> str:
    """events: uid, start, end, summary, description, location."""
    stamp = lambda d: d.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Acelune//Booking//EN", "CALSCALE:GREGORIAN"]
    for e in events:
        lines += ["BEGIN:VEVENT", f"UID:{e['uid']}@acelune", f"DTSTAMP:{stamp(datetime.now(UTC))}", f"DTSTART:{stamp(e['start'])}", f"DTEND:{stamp(e['end'])}",
                  f"SUMMARY:{_text(e['summary'])}", f"DESCRIPTION:{_text(e.get('description') or '')}", f"LOCATION:{_text(e.get('location') or '')}", "END:VEVENT"]
    return "\r\n".join([*lines, "END:VCALENDAR", ""])
