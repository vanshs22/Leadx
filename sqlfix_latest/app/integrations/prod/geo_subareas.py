"""Neighbourhoods, suburbs and nearby towns for a location, as "Name, ST" labels.

One Google search stops at roughly 120 places, however many businesses a city has. Re-asking the same question with each
sub-area name returns a different set (verified live: zero overlap between Austin and Round Rock results), so the sweep
is how discovery goes past that ceiling. Source is OpenStreetMap place nodes; no key needed. Best effort: [] on any failure."""
from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger("lead_engine.geo_subareas")
_CACHE: dict[str, list[str]] = {}
_RANK = {"city": 0, "town": 1, "suburb": 2, "village": 3, "neighbourhood": 4}  # bigger places first: more businesses per call


def _label(name: str, location: str) -> str:
    rest = location.split(",", 1)[1].strip() if "," in location else ""
    return f"{name}, {rest}" if rest else name


def _rank_names(elements: list[dict], location: str, limit: int) -> list[str]:
    home = location.split(",")[0].strip().lower()
    best: dict[str, int] = {}
    for el in elements:
        tags = el.get("tags") or {}
        name = (tags.get("name") or "").strip()
        if not name or name.lower() == home:
            continue
        rank = _RANK.get(tags.get("place") or "", 9)
        best[name] = min(rank, best.get(name, 9))
    ordered = sorted(best, key=lambda n: (best[n], n))
    return [_label(n, location) for n in ordered[:limit]]


async def sub_areas(location: str, limit: int | None = None) -> list[str]:
    from app.integrations.prod.exhaustive_discovery import _geocode, _overpass_post
    loc = (location or "").strip()
    limit = limit or int(os.getenv("LEADX_SUBAREA_MAX", "60"))
    key = f"{loc.lower()}|{limit}"
    if not loc or int(os.getenv("LEADX_SUBAREA_SWEEP", "1")) == 0:
        return []
    if key in _CACHE:
        return _CACHE[key]
    try:
        box = await _geocode(loc)
        if not box:
            return []
        pad = float(os.getenv("LEADX_SUBAREA_PAD_DEG", "0.2"))  # about 20 km, so neighbouring towns are included
        s, w, n, e = box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad
        q = (f'[out:json][timeout:60];node["place"~"^(city|town|suburb|village|neighbourhood)$"]["name"]({s},{w},{n},{e});out tags 400;')
        async with httpx.AsyncClient(timeout=70) as client:
            data = await _overpass_post(client, q)
        names = _rank_names(data.get("elements") or [], loc, limit)
    except Exception as exc:  # the main location still runs; the sweep is an extra
        logger.info("sub-area lookup failed for %s: %s", loc, type(exc).__name__)
        return []
    _CACHE[key] = names
    return names
