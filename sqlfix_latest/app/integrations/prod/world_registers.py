"""Canadian city business licences and Mexico's national business register (DENUE). Free, no key.

Rows have the same shape as ``public_registers``. A city list that fails is logged by the caller and left out.
"""
from __future__ import annotations

import asyncio
import csv
import io
import os
import re
import tempfile
import time
import unicodedata
import zipfile
from pathlib import Path
from typing import Any

import httpx

from app.integrations.prod.city_records import _pick, _quote

# words in the requested industry -> words the Canadian licence lists use. Anything else is searched as typed.
WORDS = {"dent": ("DENT",), "salon": ("SALON", "HAIR"), "barber": ("BARBER",), "nail": ("NAIL", "ESTHETIC"), "plumb": ("PLUMB",),
         "restaurant": ("RESTAURANT",), "gym": ("FITNESS", "GYM"), "law": ("LAWYER", "LEGAL"), "attorney": ("LAWYER", "LEGAL"),
         "account": ("ACCOUNTANT", "ACCOUNTING"), "realtor": ("REAL ESTATE",), "chiro": ("CHIROPRACT",), "contractor": ("CONTRACTOR",)}
# DENUE uses Mexico's industry codes (SCIAN): words -> code prefixes
SCIAN = {"dent": ("6212",), "salon": ("81211",), "barber": ("81211",), "restaurant": ("7225",), "cafe": ("722515",), "hotel": ("7211",),
         "gym": ("71394",), "plumb": ("23822",), "electric": ("23821",), "law": ("54111",), "attorney": ("54111",), "account": ("54121",),
         "real estate": ("5312",), "car wash": ("811192",), "pharmacy": ("46411",), "mechanic": ("81111",), "veterinar": ("54194",),
         "school": ("611",), "clinic": ("621",), "construction": ("236",), "contractor": ("236", "238")}
# ISO 3166-2:MX -> INEGI state number
MX_STATES = {code: f"{n:02d}" for n, code in enumerate(
    "AGU BCN BCS CAM COA COL CHP CHH CMX DUR GUA GRO HID JAL MEX MIC MOR NAY NLE OAX PUE QUE ROO SLP SIN SON TAB TAM TLA VER YUC ZAC".split(), 1)}
DENUE = "https://www.inegi.org.mx/contenidos/masiva/denue/denue_{}_csv.zip"

# city: (province, layer URL, name, address fields, industry fields, still-open filter, phone, email, website, licence id)
ARCGIS = {
    "burnaby": ("BC", "https://gis.burnaby.ca/arcgis/rest/services/OpenData/OpenData1/MapServer/17", "TRADE_NAME", ("HOUSE", "STREET"),
                ("LICENCE_TYPE_NAME",), "LICENCE_STATUS='APPROVED'", None, None, None, "LICENCE_NUMBER"),
    "victoria": ("BC", "https://maps.victoria.ca/server/rest/services/OpenData/OpenData_PermitsAndLicences/MapServer/1", "TRADE_NAME", ("CIVIC_ADDRESS",),
                 ("naics_description", "trade_description", "LICENCE_DESCRIPTION"), "licence_status='APPROVED'", None, None, None, "LICENCE_NUMBER"),
    "maple ridge": ("BC", "https://geoservices.mapleridge.ca/server/rest/services/DataCatalog/EconomicDevelopment/MapServer/2", "BusinessName",
                    ("House", "Street"), ("BusinessSubType", "BusinessDescription"), None, "Phone1", None, "WebsiteAddress", "BusinessID"),
    "coquitlam": ("BC", "https://services2.arcgis.com/Q6Lq3evZUGfPrN7o/arcgis/rest/services/Business_Licenses/FeatureServer/0", "COLBUSINESSNAME",
                  ("COL_BUSINESSADDR",), ("U_SUBCODEDESC", "U_FOLDERTYPEDESC"), None, "COL_BUSINESSPHONE", "EMAILADDRESS", None, "COL_FOLDER"),
    "delta": ("BC", "https://services9.arcgis.com/w2mu7sRltY6PiQ7J/arcgis/rest/services/Business_Licenses/FeatureServer/0", "TRADE_NAME",
              ("ADDRESS",), ("BUSINESS_TYPE",), None, None, None, None, "OBJECTID"),
}


def words(industry: str) -> tuple[str, ...]:
    return _pick(WORDS, industry) or ((w,) if len(w := industry.strip().rstrip("s").upper()) >= 3 else ())


async def arcgis_city(c: httpx.AsyncClient, key: str, industry: str, limit: int) -> list[dict]:
    from app.integrations.prod.public_registers import _row
    region, url, name, address, kinds, still_open, phone, email, website, ident = ARCGIS[key]
    terms = words(industry)
    if not terms:
        return []
    where = "(" + " OR ".join(f"UPPER({f}) LIKE {_quote(f'%{w}%')}" for f in kinds for w in terms) + ")"
    if still_open:
        where += f" AND {still_open}"
    found: dict[str, dict] = {}
    offset = 0
    while len(found) < limit:
        r = await c.get(f"{url}/query", params={"where": where, "outFields": "*", "returnGeometry": "false", "f": "json",
                                                "orderByFields": "OBJECTID", "resultOffset": offset, "resultRecordCount": 1000})
        r.raise_for_status()
        body = r.json()
        if body.get("error"):  # ArcGIS reports a bad query with status 200
            raise RuntimeError("arcgis_query_failed")
        page = [f["attributes"] for f in body.get("features") or []]
        for a in page:
            street = " ".join(str(a.get(f) or "").strip() for f in address).split("\n")[0].strip()
            found.setdefault(str(a.get(ident)), _row(  # a renewed licence appears once per year
                f"licences_{key.replace(' ', '_')}", a.get(ident), url, a.get(name), street=street, city=key, region=region,
                phone=str(a.get(phone) or "").strip() or None, email=a.get(email), website=a.get(website), category=a.get(kinds[0])))
        offset += len(page)
        if len(page) < 1000 and not body.get("exceededTransferLimit") or not page:
            break
    return list(found.values())[:limit]


def _plain(value: Any) -> str:
    return unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().strip().lower()


def read_denue(path: Path, prefixes: tuple[str, ...], region: str, city: str, limit: int) -> list[dict]:
    """Matching rows of one downloaded state file. The most reachable businesses are not sorted first: file order is kept."""
    from app.integrations.prod.public_registers import _row
    wanted = _plain(city)
    out: list[dict] = []
    with zipfile.ZipFile(path) as z:
        member = next(n for n in z.namelist() if n.startswith("conjunto_de_datos/"))
        for r in csv.DictReader(io.TextIOWrapper(z.open(member), encoding="latin-1")):
            if not r["CODIGO_ACT"].startswith(prefixes):
                continue
            if wanted and wanted not in ("mexico city", "ciudad de mexico") and wanted not in (_plain(r["MUNICIPIO"]), _plain(r["LOCALIDAD"])):
                continue
            street = " ".join(x for x in (r["NOM_VIAL"], r["NUMERO_EXT"]) if x and x != "0")
            out.append(_row("denue", r["ID"], "https://www.inegi.org.mx/app/descarga/?ti=6", r["NOM_ESTAB"], street=street,
                            city=r["MUNICIPIO"], region=region, postcode=r["COD_POSTAL"], phone=r["TELEFONO"].strip() or None,
                            email=r["CORREOELEC"].strip().lower() or None, website=r["WWW"].strip().lower() or None, category=r["NOMBRE_ACT"]))
            if len(out) >= limit:
                break
    return out


async def _download(c: httpx.AsyncClient, part: str) -> Path | None:
    """The state file, kept for 30 days. None when INEGI has no such part (it answers with a web page)."""
    folder = Path(os.getenv("LEADX_CACHE_DIR") or tempfile.gettempdir()) / "leadx_denue"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{part}.zip"
    if path.exists() and time.time() - path.stat().st_mtime < 30 * 86400:
        return path
    partial = path.with_suffix(f".{os.getpid()}.part")
    try:
        async with c.stream("GET", DENUE.format(part)) as r:
            r.raise_for_status()
            with partial.open("wb") as f:
                async for chunk in r.aiter_bytes():
                    f.write(chunk)
        if not zipfile.is_zipfile(partial):
            return None
        partial.replace(path)
        return path
    finally:
        partial.unlink(missing_ok=True)


async def denue(c: httpx.AsyncClient, industry: str, region: str, city: str, limit: int) -> list[dict]:
    prefixes, state = _pick(SCIAN, industry), MX_STATES.get(region)
    if not prefixes or not state:
        return []
    paths = [await _download(c, state)]
    if paths == [None]:  # the largest states are split in two
        paths = [await _download(c, f"{state}_{n}") for n in (1, 2)]
    out: list[dict] = []
    for path in paths:
        if path and len(out) < limit:
            out += await asyncio.to_thread(read_denue, path, prefixes, region, city, limit - len(out))
    return out


def sources(country: str, region: str | None) -> list:
    """Register functions for Canada and Mexico, in the form ``public_registers`` calls them."""
    region = (region or "").upper().removeprefix(f"{country}-")
    if country == "MX" and region:  # a whole-country read would be 32 files
        async def mexico(c, industry, city, limit):
            return await denue(c, industry, region, city, limit)
        return [mexico]
    if country != "CA" or region not in ("", "BC", "AB"):
        return []

    async def calgary(c, industry, city, limit):
        from app.integrations.prod.public_registers import _row, _socrata
        terms = words(industry)
        if not terms or (city and city.lower() != "calgary"):
            return []
        where = "jobstatusdesc='Licensed' and (" + " or ".join(f"upper(licencetypes) like {_quote(f'%{w}%')}" for w in terms) + ")"
        rows = await _socrata(c, "data.calgary.ca", "vdjc-pybd", where, "getbusid", limit)
        return [_row("calgary", r.get("getbusid"), "https://data.calgary.ca/d/vdjc-pybd", r.get("tradename"), street=r.get("address"),
                     city="calgary", region="AB", category=r.get("licencetypes")) for r in rows]

    def licences(key: str):
        async def run(c, industry, city, limit):
            return await arcgis_city(c, key, industry, limit) if not city or city.lower() == key else []
        run.__name__ = f"licences_{key.replace(' ', '_')}"
        return run

    bc = [licences(k) for k in ARCGIS] if region in ("", "BC") else []
    return bc + ([calgary] if region in ("", "AB") else [])
