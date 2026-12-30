"""The place an order names, as a shape: every borough and neighbourhood of a city counts, neighbouring towns do not."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

from app.integrations.prod import egress
from app.integrations.prod.geonix_client import live_calls_allowed

logger = logging.getLogger("lead_engine.area")
_RANK = {"borough": 0, "suburb": 1, "town": 2, "village": 3, "quarter": 4, "neighbourhood": 5, "hamlet": 6}
_MAX_POINTS = 600  # of the outline; more only makes every row slower to test
_cache: dict[tuple, "Area"] = {}


@dataclass(frozen=True)
class Area:
    bbox: tuple[float, float, float, float]  # south, west, north, east
    rings: tuple = ()  # closed rings of (lon, lat); empty when the geocoder knows only a box
    names: tuple = ()  # the city first, then the places inside it, bigger ones first

    def _edges(self):
        for ring in self.rings:
            for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
                if y1 != y2:
                    yield x1, y1, x2, y2

    def contains(self, lat: float, lon: float) -> bool:
        south, west, north, east = self.bbox
        if not (south <= lat <= north and west <= lon <= east):
            return False
        if not self.rings:
            return True
        return sum((y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1
                   for x1, y1, x2, y2 in self._edges()) % 2 == 1

    def sql(self, x: str = "bbox.xmin", y: str = "bbox.ymin") -> str:
        """The same test for DuckDB. Every number here went through float(), so nothing from outside reaches the text."""
        south, west, north, east = (float(v) for v in self.bbox)
        box = f"{x} BETWEEN {west!r} AND {east!r} AND {y} BETWEEN {south!r} AND {north!r}"
        crossings = [f"(({float(y1)!r} > {y}) != ({float(y2)!r} > {y}) AND {x} < {(float(x2) - float(x1)) / (float(y2) - float(y1))!r} * ({y} - {float(y1)!r}) + {float(x1)!r})::int"
                     for x1, y1, x2, y2 in self._edges()]
        return f"{box} AND list_sum([{', '.join(crossings)}]) % 2 = 1" if crossings else box

    def has(self, row: dict) -> bool:
        """A business from any source: by its position when it has one, else by the place written in its address."""
        try:
            return self.contains(float(row["lat"]), float(row["lon"]))
        except (KeyError, TypeError, ValueError):
            pass
        if str(row.get("city") or "").strip().lower() in self.names:
            return True
        found = "|".join(re.escape(n) for n in self.names)
        return bool(found and re.search(rf",\s*(?:{found})\s*(?:,|\s+[a-z]{{2}}\b|$)", str(row.get("address") or "").lower()))


def _outline(geo: dict) -> tuple:
    kind, at = geo.get("type"), geo.get("coordinates")
    polygons = [at] if kind == "Polygon" else at if kind == "MultiPolygon" else []
    rings = [[(float(p[0]), float(p[1])) for p in ring] for polygon in polygons for ring in polygon]
    step = sum(len(r) for r in rings) // _MAX_POINTS + 1
    return tuple(tuple(r[::step] + [r[0]]) for r in rings if len(r) > 3)


async def _fetch(country: str, region: Optional[str], city: str) -> Optional[dict]:
    """The geocoder's best answer that is a place, not the whole state or country."""
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    from app.integrations.prod.exhaustive_discovery import HTTP_HEADERS, NOMINATIM_URL
    if not live_calls_allowed():
        return None
    assert_provider_allowed("maps")
    params = {"q": ", ".join(x for x in (city, region, country) if x), "countrycodes": country.lower(), "format": "json",
              "limit": 5, "polygon_geojson": 1, "polygon_threshold": 0.001}
    async with egress.client(timeout=25, headers=HTTP_HEADERS) as client:
        r = await client.get(NOMINATIM_URL, params=params)
        r.raise_for_status()
    hits = [x for x in r.json() or [] if x.get("addresstype") not in ("state", "country")]
    if country == "US" and not region and sum(x.get("addresstype") in ("city", "town") for x in hits) > 1:
        return None  # which of the several Springfields is not said: the name alone takes them all
    return hits[0] if hits else None


async def _places_inside(area: Area) -> list[str]:
    """Boroughs, suburbs and neighbourhoods, from OpenStreetMap."""
    from app.integrations.prod.exhaustive_discovery import _overpass_post
    south, west, north, east = area.bbox
    query = (f'[out:json][timeout:60];node["place"~"^({"|".join(_RANK)})$"]["name"]({south},{west},{north},{east});out 1500;')
    async with egress.client(timeout=70) as client:
        data = await _overpass_post(client, query)
    found: dict[str, int] = {}
    for el in data.get("elements") or []:
        tags = el.get("tags") or {}
        name = str(tags.get("name:en") or tags.get("name") or "").strip().lower()
        if name and area.contains(float(el.get("lat") or 0), float(el.get("lon") or 0)):
            found[name] = min(_RANK.get(tags.get("place"), 9), found.get(name, 9))
    return sorted(found, key=lambda n: (found[n], n))


def _names(city: str, inside: list[str]) -> tuple:
    """The map says "The Bronx", an address says "Bronx": both are the place."""
    return tuple(dict.fromkeys([city.lower(), *inside, *(n.removeprefix("the ") for n in inside)]))


def _saved(key: str) -> Optional[Area]:
    # shortcut: a saved boundary never expires. Delete its row if a city's limits change.
    try:
        from app.memory.supabase_client import get_supabase
        rows = get_supabase().table("leadx_areas").select("area").eq("key", key).limit(1).execute().data or []
        if not rows:
            return None
        a = rows[0]["area"]
        return Area(tuple(a["bbox"]), tuple(tuple(tuple(p) for p in ring) for ring in a["rings"]), tuple(a["names"]))
    except Exception as exc:  # it is only a saving: the geocoder is asked
        logger.info("saved area not read: %s", type(exc).__name__)
        return None


def _save(key: str, area: Area) -> None:
    try:
        from app.memory.supabase_client import get_supabase
        get_supabase().table("leadx_areas").upsert({"key": key, "area": {"bbox": area.bbox, "rings": area.rings, "names": area.names}},
                                                   on_conflict="key").execute()
    except Exception as exc:
        logger.info("area not saved: %s", type(exc).__name__)


async def _fetch_again(country: str, region: str, city: str) -> Optional[dict[str, Any]]:
    """The free geocoder is often busy: three tries, a longer wait each time."""
    for attempt in (1, 2, 3):
        try:
            return await _fetch(country, region, city)
        except Exception:
            if attempt == 3:
                raise
            await asyncio.sleep(attempt * float(os.getenv("LEADX_AREA_RETRY_SECONDS", "2")))


async def resolve(country: str, region: Optional[str], city: Optional[str]) -> Optional[Area]:
    """None for a whole state or country, and when the geocoder cannot say: the caller then matches the city's name."""
    city = (city or "").strip()
    if not city or os.getenv("LEADX_AREA_SHAPES", "1") == "0":
        return None
    key = (country, (region or "").upper(), city.lower())
    if key in _cache:
        return _cache[key]
    stored = "|".join(key)
    if found := await asyncio.to_thread(_saved, stored):
        _cache[key] = found
        return found
    try:
        hit = await _fetch_again(*key[:2], city)
        if not hit:
            return None
        south, north, west, east = (float(v) for v in hit["boundingbox"])
        area = Area((south, west, north, east), _outline(hit.get("geojson") or {}), (city.lower(),))
    except Exception as exc:
        logger.warning("area of %s not found: %s", city, type(exc).__name__)
        return None
    try:
        inside = await _places_inside(area)
    except Exception as exc:  # the shape still selects; only addresses without a position and the sub-area searches need names
        logger.info("places inside %s not listed: %s", city, type(exc).__name__)
        return area  # not cached, so the names are asked again
    _cache[key] = area = Area(area.bbox, area.rings, _names(city, inside))
    await asyncio.to_thread(_save, stored, area)
    return area
