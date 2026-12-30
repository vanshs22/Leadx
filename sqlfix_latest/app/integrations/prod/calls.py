"""Text, WhatsApp and call a lead with the customer's own Twilio account. One person, one click: nothing automatic.

Quiet hours are judged by the lead's place. Where the place is unknown, only an hour that is daytime everywhere in
the US is allowed. A lead tagged "do not contact" is never messaged.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_ZONES = {"America/New_York": "CT DE DC FL GA IN KY ME MD MA MI NH NJ NY NC OH PA RI SC VT VA WV", "America/Chicago": "AL AR IL IA KS LA MN MS MO NE ND OK SD TN TX WI",
          "America/Denver": "CO ID MT NM UT WY", "America/Phoenix": "AZ", "America/Los_Angeles": "CA NV OR WA", "America/Anchorage": "AK", "Pacific/Honolulu": "HI"}
_BY_STATE = {state: zone for zone, states in _ZONES.items() for state in states.split()}


def too_late(state: str, country: str, now: datetime | None = None) -> str | None:
    """Why it is the wrong hour to contact someone there, or None."""
    now = now or datetime.now(timezone.utc)
    if str(country).upper() in ("GB", "UK"):
        zones = ["Europe/London"]
    elif str(state).upper() in _BY_STATE:
        zones = [_BY_STATE[str(state).upper()]]
    else:
        zones = ["America/New_York", "Pacific/Honolulu"]
    for name in zones:
        hour = now.astimezone(ZoneInfo(name)).hour
        if not 8 <= hour < 21:
            return f"It is {hour}:00 in {name.split('/')[1].replace('_', ' ')}. Messages and calls go between 08:00 and 21:00 there."
    return None


def number(value: str) -> str:
    digits = re.sub(r"[^\d+]", "", str(value or ""))
    if not re.fullmatch(r"\+\d{8,15}", digits):
        raise ValueError("This lead has no number in international form (+1…, +44…)")
    return digits
