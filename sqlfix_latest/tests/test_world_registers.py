import csv
import io
import zipfile

import httpx
import pytest

from app.integrations.prod import world_registers as w
from app.integrations.prod.public_registers import _sources, register_places


def test_which_lists_answer_a_search():
    assert [f.__name__ for f in _sources("CA", "AB")] == ["calgary"]
    assert len(_sources("CA", "BC")) == 5 and not _sources("CA", "ON")
    assert _sources("MX", "MX-JAL") and not _sources("MX", None)
    assert w.MX_STATES["CMX"] == "09" and w.MX_STATES["MEX"] == "15" and w.MX_STATES["ZAC"] == "32"


def test_mexico_rows_are_filtered_by_industry_and_city(tmp_path):
    cols = "ID NOM_ESTAB CODIGO_ACT NOMBRE_ACT NOM_VIAL NUMERO_EXT COD_POSTAL MUNICIPIO LOCALIDAD TELEFONO CORREOELEC WWW".split()
    text = io.StringIO()
    out = csv.DictWriter(text, cols)
    out.writeheader()
    base = dict.fromkeys(cols, "")
    out.writerow(base | {"ID": "1", "NOM_ESTAB": "CLINICA UNO", "CODIGO_ACT": "621211", "MUNICIPIO": "Zapopan", "TELEFONO": "3312345678", "CORREOELEC": "A@UNO.MX"})
    out.writerow(base | {"ID": "2", "NOM_ESTAB": "TACOS", "CODIGO_ACT": "722514", "MUNICIPIO": "Zapopan"})
    out.writerow(base | {"ID": "3", "NOM_ESTAB": "CLINICA TRES", "CODIGO_ACT": "621211", "MUNICIPIO": "Tlaquepaque"})
    path = tmp_path / "14.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("conjunto_de_datos/denue_inegi_14_.csv", text.getvalue().encode("latin-1"))
    rows = w.read_denue(path, ("6212",), "JAL", "zapopan", 10)
    assert [(r["id"], r["phone"], r["email"]) for r in rows] == [("1", "3312345678", "a@uno.mx")]


@pytest.mark.asyncio
async def test_a_city_list_is_read_once_per_licence(monkeypatch):
    attrs = {"LICENCE_NUMBER": "7", "TRADE_NAME": "SMILE DENTAL", "HOUSE": "1", "STREET": "MAIN ST", "LICENCE_TYPE_NAME": "DENTIST"}
    seen = []

    def handler(request):
        seen.append(request.url.params["where"])
        return httpx.Response(200, json={"features": [{"attributes": attrs}, {"attributes": attrs}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        rows = await w.arcgis_city(c, "burnaby", "dentist", 100)
    assert [(r["name"], r["street"], r["region"]) for r in rows] == [("Smile Dental", "1 Main St", "BC")]
    assert "LIKE '%DENT%'" in seen[0] and "LICENCE_STATUS='APPROVED'" in seen[0]


def test_the_same_business_twice_is_kept_once():
    from app.integrations.prod.public_registers import _row, _unique
    rows = [_row("a", i, "", "Smile Dental", street="1 Main St") for i in range(2)]
    rows += [_row("a", i, "", "Consultorio Dental", street="Av Juarez") for i in (3, 4)]
    assert len(_unique(rows)) == 3


def test_washington_plumbers_are_found_by_licence_type():
    import asyncio

    from app.integrations.prod import public_registers as p

    asked = []

    async def fake(c, host, dataset, where, order, limit):
        asked.append(where)
        return []

    real, p._socrata = p._socrata, fake
    try:
        asyncio.run(p._washington_contractors(None, "plumber", "Seattle", 5))
    finally:
        p._socrata = real
    assert "contractorlicensetypecodedesc) like '%PLUMB%'" in asked[0]
