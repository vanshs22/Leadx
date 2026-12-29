"""New leads as rows in the customer's Google Sheet. The sheet is made on the first send, in their own Google Drive.

Rows are written in one request per group: Google allows about 60 writes a minute per account."""
from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx

API = "https://sheets.googleapis.com/v4/spreadsheets"
HEADER = ["Company", "Contact", "Phone", "Email", "Website", "Address", "City", "State", "Industry", "Tier", "Other emails", "Services", "Social links"]
# shortcut: one worker process; with several, make the sheet when the account is connected instead
_making = threading.Lock()


def row(lead: dict, assignment: dict) -> list[str]:
    email = str(lead.get("email") or "")
    links = lead.get("social_links") or {}
    cells: list[Any] = [
        lead.get("company_name"), " ".join(x for x in (lead.get("first_name"), lead.get("last_name")) if x), lead.get("phone"), email,
        lead.get("website"), lead.get("address"), lead.get("city"), lead.get("state"), lead.get("category"), assignment.get("tier"),
        "; ".join(e for e in lead.get("emails") or [] if str(e).lower() != email.lower()),
        "; ".join(str(s) for s in lead.get("services") or []),
        "; ".join(str(v) for v in (links.values() if isinstance(links, dict) else links) if v)]
    return ["" if c is None else str(c) for c in cells]


async def append(client: httpx.AsyncClient, connection: dict, cfg: dict, rows: list[list[str]]) -> httpx.Response:
    """Add ``rows`` to the connection's sheet. ``valueInputOption=RAW``: a business name is never run as a formula."""
    headers = {"Authorization": f"Bearer {cfg.get('access_token')}"}
    sheet = cfg.get("spreadsheet_id")
    if not sheet:
        await asyncio.to_thread(_making.acquire)  # two jobs finishing together must not make two sheets
        try:
            sheet = _saved(connection).get("spreadsheet_id")
            if not sheet:
                made = await client.post(API, headers=headers, json={"properties": {"title": "Acelune leads"}})
                if made.status_code >= 400:
                    return made
                sheet = made.json()["spreadsheetId"]
                _remember(connection, {**cfg, "spreadsheet_id": sheet})
                rows = [HEADER, *rows]
        finally:
            _making.release()
        cfg["spreadsheet_id"] = sheet
    return await client.post(f"{API}/{sheet}/values/A1:append", headers=headers,
                             params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}, json={"values": rows})


def _saved(connection: dict) -> dict:
    from app.integrations.prod.connectors import _config, _sb
    found = _sb().table("integration_connections").select("*").eq("id", connection["id"]).limit(1).execute().data
    return _config(found[0]) if found else {}


def _remember(connection: dict, cfg: dict) -> None:
    from app.integrations.prod.connectors import _sb, encrypt_config
    _sb().table("integration_connections").update({"secret_ref": encrypt_config(cfg)}).eq("id", connection["id"]).execute()
