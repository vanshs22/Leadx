"""LeadX 11.0 connector registry.

Connections are tenant-scoped, optionally user-owned, encrypted at rest, and can
use either LeadX-managed OAuth (platform app credentials + user's account) or
customer BYOK credentials. A universal HTTP/webhook adapter keeps the connector
surface extensible without requiring a bespoke adapter for every SaaS tool.
"""
from __future__ import annotations

import html
import logging
import os
import re
import ssl
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote
import asyncio
import httpx
from app.integrations.prod import data_keys
from app.integrations.prod.crypto_config import encrypt_config, decrypt_config
from app.memory.supabase_client import get_supabase

logger = logging.getLogger("lead_engine.connectors")

# Native connectors + broad catalog. Provider adapters are deliberately explicit;
# generic_http/webhook cover tools without a native adapter.
PROVIDERS = {
    "smtp": {"name": "Mailbox (SMTP)", "purpose": "Send from your own mailbox; add imap_host to read replies", "auth": "byok", "category": "email"},
    "gmail": {"name": "Gmail", "purpose": "Email / replies / activity", "auth": "oauth_or_byok", "category": "email"},
    "google_calendar": {"name": "Google Calendar", "purpose": "Calendar / scheduling", "auth": "oauth_or_byok", "category": "productivity"},
    "google_drive": {"name": "Google Drive", "purpose": "Files / documents", "auth": "oauth_or_byok", "category": "productivity"},
    "google_sheets": {"name": "Google Sheets", "purpose": "Spreadsheet sync", "auth": "oauth_or_byok", "category": "data"},
    "outlook": {"name": "Outlook / Microsoft 365", "purpose": "Email / calendar", "auth": "oauth_or_byok", "category": "email"},
    "microsoft_calendar": {"name": "Microsoft Calendar", "purpose": "Calendar / scheduling", "auth": "oauth_or_byok", "category": "productivity"},
    "microsoft_teams": {"name": "Microsoft Teams", "purpose": "Notifications / collaboration", "auth": "oauth_or_byok", "category": "collaboration"},
    "hubspot": {"name": "HubSpot", "purpose": "CRM / marketing sync", "auth": "oauth_or_byok", "category": "crm"},
    "salesforce": {"name": "Salesforce", "purpose": "CRM / revenue sync", "auth": "oauth_or_byok", "category": "crm"},
    "pipedrive": {"name": "Pipedrive", "purpose": "CRM / deals", "auth": "api_key_or_oauth", "category": "crm"},
    "close": {"name": "Close", "purpose": "CRM / sales", "auth": "api_key", "category": "crm"},
    "gohighlevel": {"name": "GoHighLevel", "purpose": "CRM / agency delivery", "auth": "oauth_or_byok", "category": "crm"},
    "slack": {"name": "Slack", "purpose": "Alerts / operations", "auth": "oauth_or_byok", "category": "collaboration"},
    **{key: {"name": name, "purpose": "Your own account, used for your leads before ours", "auth": "byok", "category": "data"}
       for key, name in (("apollo", "Apollo"), ("hunter", "Hunter"), ("peopledatalabs", "People Data Labs"),
                         ("fullenrich", "FullEnrich"), ("google_places", "Google Places"))},
    "twilio": {"name": "Twilio", "purpose": "Text, WhatsApp and call your leads", "auth": "byok", "category": "calls"},
    "caldav": {"name": "CalDAV (Apple, Fastmail, Nextcloud)", "purpose": "Calendar / scheduling", "auth": "byok", "category": "productivity"},
    "ics": {"name": "Calendar link (ICS)", "purpose": "Read busy times from a calendar's secret address", "auth": "byok", "category": "productivity"},
    "calcom": {"name": "Cal.com", "purpose": "Scheduling", "auth": "api_key_or_oauth", "category": "scheduling"},
    "notion": {"name": "Notion", "purpose": "Knowledge / records", "auth": "api_key_or_oauth", "category": "productivity"},
    "airtable": {"name": "Airtable", "purpose": "Database / operations", "auth": "api_key_or_oauth", "category": "data"},
    "asana": {"name": "Asana", "purpose": "Tasks / projects", "auth": "api_key_or_oauth", "category": "productivity"},
    "clickup": {"name": "ClickUp", "purpose": "Tasks / projects", "auth": "api_key", "category": "productivity"},
    "linear": {"name": "Linear", "purpose": "Issues / engineering", "auth": "api_key", "category": "productivity"},
    "zapier": {"name": "Zapier", "purpose": "Automation", "auth": "webhook", "category": "automation"},
    "make": {"name": "Make", "purpose": "Automation", "auth": "webhook", "category": "automation"},
    "n8n": {"name": "n8n", "purpose": "Automation", "auth": "webhook", "category": "automation"},
    "webhook": {"name": "Webhooks", "purpose": "Universal event delivery", "auth": "secret", "category": "developer"},
    "generic_http": {"name": "HTTP API / BYOK", "purpose": "Connect any API you control", "auth": "byok", "category": "developer"},
}


def _sb():
    return get_supabase()


def list_providers() -> list[dict]:
    return [{"provider": k, **v} for k, v in PROVIDERS.items()]


def list_connections(tenant_id: str) -> list[dict]:
    rows = (_sb().table("integration_connections")
        .select("id,provider,status,external_account_id,scopes,metadata,last_sync_at,last_error,created_at,updated_at,auth_mode,connection_name,owner_user_id")
        .eq("tenant_id", tenant_id).order("created_at", desc=True).execute().data or [])
    # Presentation-safe contract: never expose encrypted secrets, provider IDs,
    # OAuth metadata, internal user IDs, or raw provider responses to the portal.
    safe=[]
    for row in rows:
        safe.append({
            "id": row.get("id"), "provider": row.get("provider"), "status": row.get("status"),
            "connection_name": row.get("connection_name") or row.get("provider"),
            "auth_mode": row.get("auth_mode") or "platform",
            "last_sync_at": row.get("last_sync_at"), "last_error": row.get("last_error"),
            "created_at": row.get("created_at"), "updated_at": row.get("updated_at"),
            "has_credentials": True,
        })
    return safe


def save_connection(
    tenant_id: str,
    provider: str,
    config: dict,
    metadata: dict | None = None,
    *,
    owner_user_id: str | None = None,
    connection_name: str | None = None,
    auth_mode: str | None = None,
    external_account_id: str | None = None,
    scopes: list[str] | None = None,
) -> dict:
    if provider not in PROVIDERS:
        raise ValueError("Unsupported connector")
    if not isinstance(config, dict):
        raise ValueError("connector config must be an object")
    if provider == "smtp":
        from app.integrations.prod import mailboxes
        problem = mailboxes.check(config)
        if problem:
            raise ValueError(problem)
        connection_name = config["from_email"]  # one connection per address
        auth_mode = "byok"
    from app.integrations.prod.net_safety import unsafe_config_url
    if problem := unsafe_config_url(config):
        raise ValueError(problem)
    auth_mode = auth_mode or ("byok" if any(k in config for k in ("api_key", "access_token", "client_secret")) else "platform")
    if auth_mode not in {"platform", "byok"}:
        raise ValueError("invalid auth mode")
    if config.get("refresh_token") and not config.get("expires_at"):
        config = {**config, "expires_at": time.time() + float(config.get("expires_in") or 3600)}
    blob = encrypt_config(config)
    q = _sb().table("integration_connections").select("id") .eq("tenant_id", tenant_id).eq("provider", provider)
    if external_account_id:
        q = q.eq("external_account_id", external_account_id)
    elif connection_name:
        q = q.eq("connection_name", connection_name)
    existing = q.limit(1).execute().data or []
    payload = {
        "tenant_id": tenant_id, "provider": provider, "status": "connected", "secret_ref": blob,
        "metadata": metadata or {}, "updated_at": datetime.now(timezone.utc).isoformat(),
        "auth_mode": auth_mode, "connection_name": connection_name or PROVIDERS[provider]["name"],
        "owner_user_id": owner_user_id, "external_account_id": external_account_id,
        "scopes": scopes or [],
    }
    if existing:
        row = _sb().table("integration_connections").update(payload).eq("id", existing[0]["id"]).execute().data or []
    else:
        row = _sb().table("integration_connections").insert(payload).execute().data or []
    return {k: v for k, v in (row[0] if row else {"provider": provider, "status": "connected"}).items() if k != "secret_ref"}



def select_connection(tenant_id: str, provider: str, *, connection_id: str | None = None, owner_user_id: str | None = None) -> dict | None:
    """Resolve one tenant connection deterministically; never pick another tenant's account."""
    q = _sb().table("integration_connections").select("*").eq("tenant_id", tenant_id).eq("provider", provider).eq("status", "connected")
    if connection_id:
        q = q.eq("id", connection_id)
    elif owner_user_id:
        q = q.eq("owner_user_id", owner_user_id)
    rows = q.order("updated_at", desc=True).limit(1).execute().data or []
    return rows[0] if rows else None

def resolve_connection(
    tenant_id: str,
    provider: str,
    *,
    connection_id: str | None = None,
    owner_user_id: str | None = None,
) -> dict | None:
    """Resolve a tenant connector while preserving disabled/unconfigured state.

    ``select_connection`` remains the compatibility helper for callers that only
    want a connected row.  Delivery uses this variant so it can explicitly
    decline disabled connectors instead of silently treating them as missing.
    """
    q = _sb().table("integration_connections").select("*").eq("tenant_id", tenant_id).eq("provider", provider)
    if connection_id:
        q = q.eq("id", connection_id)
    elif owner_user_id:
        q = q.eq("owner_user_id", owner_user_id)
    rows = q.order("updated_at", desc=True).limit(20).execute().data or []
    connected = [row for row in rows if str(row.get("status") or "").lower() == "connected"]
    return (connected or rows or [None])[0]


def _config(row: dict) -> dict:
    blob = row.get("secret_ref")
    if not blob:
        return {}
    cfg = decrypt_config(blob)
    if cfg.get("refresh_token") and time.time() > float(cfg.get("expires_at") or 0) - 120:
        cfg = _refresh(row, cfg)
    return cfg


def _refresh(row: dict, cfg: dict) -> dict:
    """A new access token from the refresh token, saved. On failure the old settings are returned and the call fails visibly."""
    # shortcut: a blocking call a few times an hour per connection; move to a background job with hundreds of them.
    provider = row.get("provider")
    try:
        app = oauth_config(provider)
        r = httpx.post(app["token"], timeout=15, headers={"Accept": "application/json"}, data={
            "grant_type": "refresh_token", "refresh_token": cfg["refresh_token"],
            "client_id": app["client_id"], "client_secret": app["client_secret"]})
        r.raise_for_status()
        new = {**cfg, **r.json()}  # keeps the old refresh token when the provider does not send a new one
        new["expires_at"] = time.time() + float(new.get("expires_in") or 3600)
        _sb().table("integration_connections").update({"secret_ref": encrypt_config(new)}).eq("id", row["id"]).execute()
        return new
    except Exception as exc:
        logger.warning("token refresh failed provider=%s: %s", provider, type(exc).__name__)
        return cfg


CALENDARS = ("google_calendar", "microsoft_calendar", "outlook", "caldav", "ics")


def calendar_rows(tenant_id: str) -> list[dict]:
    return _sb().table("integration_connections").select("*").eq("tenant_id", tenant_id).in_("provider", list(CALENDARS)) \
        .eq("status", "connected").order("id").execute().data or []


def _public(url: str) -> str:
    from app.integrations.prod.net_safety import is_public_url
    ok, why = is_public_url(url)
    if not ok:
        raise ValueError(f"address refused: {why}")
    return url


def _dav(method: str, cfg: dict, url: str, body: str = "", headers: dict | None = None) -> httpx.Response:
    auth = (str(cfg.get("username") or ""), str(cfg.get("password") or ""))
    r = httpx.request(method, _public(url), auth=auth, content=body.encode(), headers=headers or {}, timeout=15)  # no redirects: the password stays on this host
    r.raise_for_status()
    return r


def calendar_busy(row: dict, start: datetime, end: datetime, default_tz: str) -> list[tuple[datetime, datetime]]:
    """Busy times of one connected calendar. Raises when it cannot be read. Blocking."""
    from app.integrations.prod import booking
    provider, cfg = row["provider"], _config(row)
    token = {"Authorization": f"Bearer {cfg.get('access_token')}"}
    at = lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if provider == "ics":
        url = str(cfg.get("url") or "").replace("webcal://", "https://")
        for _ in range(4):
            r = httpx.get(_public(url), timeout=15)
            if r.status_code not in (301, 302, 303, 307, 308):
                break
            url = str(r.next_request.url)
        r.raise_for_status()
        if "BEGIN:VCALENDAR" not in r.text[:2000]:
            raise ValueError("not a calendar file")
        return booking.busy_from_ics(r.text, start, end, default_tz)
    if provider == "caldav":
        stamp = lambda d: d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        query = ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><c:calendar-data/></d:prop>'
                 '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
                 f'<c:time-range start="{stamp(start)}" end="{stamp(end)}"/></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>')
        r = _dav("REPORT", cfg, str(cfg.get("url") or ""), query, {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"})
        files = re.findall(r"<(?:\w+:)?calendar-data[^>]*>(.*?)</(?:\w+:)?calendar-data>", r.text, re.S)
        return [span for f in files for span in booking.busy_from_ics(html.unescape(f), start, end, default_tz)]
    if provider == "google_calendar":
        r = httpx.post("https://www.googleapis.com/calendar/v3/freeBusy", headers=token, timeout=15,
                       json={"timeMin": at(start), "timeMax": at(end), "items": [{"id": "primary"}]})
        r.raise_for_status()
        cal = r.json()["calendars"]["primary"]
        if cal.get("errors"):
            raise ValueError("calendar refused")
        return [(datetime.fromisoformat(b["start"].replace("Z", "+00:00")), datetime.fromisoformat(b["end"].replace("Z", "+00:00"))) for b in cal.get("busy", [])]
    out, url = [], "https://graph.microsoft.com/v1.0/me/calendarView"
    params = {"startDateTime": at(start), "endDateTime": at(end), "$select": "start,end,showAs,isCancelled", "$top": "100"}
    while url:
        r = httpx.get(url, params=params, headers={**token, "Prefer": 'outlook.timezone="UTC"'}, timeout=15)
        r.raise_for_status()
        data = r.json()
        for e in data.get("value", []):
            if e.get("showAs") != "free" and not e.get("isCancelled"):
                out.append(tuple(datetime.fromisoformat(e[k]["dateTime"][:19]).replace(tzinfo=timezone.utc) for k in ("start", "end")))
        url, params = data.get("@odata.nextLink"), None
        if url and not url.startswith("https://graph.microsoft.com/"):
            raise ValueError("unexpected next page address")
    return out


def calendar_add(row: dict, event: dict, meeting: str = "") -> dict:
    """Write one meeting. Returns {"id", "join_url"}; {} for a read-only calendar. Blocking."""
    from app.integrations.prod import booking
    provider, cfg = row["provider"], _config(row)
    token = {"Authorization": f"Bearer {cfg.get('access_token')}"}
    at = lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    if provider == "caldav":
        url = str(cfg.get("url") or "").rstrip("/") + f"/{event['uid']}.ics"
        _dav("PUT", cfg, url, booking.ics_calendar([event]), {"Content-Type": "text/calendar; charset=utf-8"})
        return {"id": event["uid"]}
    if provider == "google_calendar":
        body = {"summary": event["summary"], "description": event["description"], "location": event["location"],
                "start": {"dateTime": at(event["start"]) + "Z"}, "end": {"dateTime": at(event["end"]) + "Z"}}
        if meeting == "meet":
            body["conferenceData"] = {"createRequest": {"requestId": event["uid"], "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
        r = httpx.post("https://www.googleapis.com/calendar/v3/calendars/primary/events", params={"conferenceDataVersion": 1}, headers=token, json=body, timeout=15)
        r.raise_for_status()
        return {"id": r.json()["id"], "join_url": r.json().get("hangoutLink")}
    if provider in ("outlook", "microsoft_calendar"):
        body = {"subject": event["summary"], "body": {"contentType": "text", "content": event["description"]},
                "location": {"displayName": event["location"]}, "start": {"dateTime": at(event["start"]), "timeZone": "UTC"},
                "end": {"dateTime": at(event["end"]), "timeZone": "UTC"}}
        if meeting == "teams":
            body |= {"isOnlineMeeting": True, "onlineMeetingProvider": "teamsForBusiness"}
        r = httpx.post("https://graph.microsoft.com/v1.0/me/events", headers=token, json=body, timeout=15)
        r.raise_for_status()
        return {"id": r.json()["id"], "join_url": (r.json().get("onlineMeeting") or {}).get("joinUrl")}
    return {}


def calendar_remove(row: dict, ref: str) -> None:
    provider, cfg = row["provider"], _config(row)
    if provider == "caldav":
        _dav("DELETE", cfg, str(cfg.get("url") or "").rstrip("/") + f"/{ref}.ics")
        return
    base = {"google_calendar": "https://www.googleapis.com/calendar/v3/calendars/primary/events/",
            "outlook": "https://graph.microsoft.com/v1.0/me/events/", "microsoft_calendar": "https://graph.microsoft.com/v1.0/me/events/"}.get(provider)
    if base:
        httpx.delete(base + quote(ref, safe=""), headers={"Authorization": f"Bearer {cfg.get('access_token')}"}, timeout=15).raise_for_status()


def customer_data_keys(tenant_id: str) -> dict[str, str]:
    """This workspace's own data provider keys, by the variable name each adapter reads. Blocking."""
    try:
        rows = (_sb().table("integration_connections").select("provider,secret_ref").eq("tenant_id", tenant_id).eq("status", "connected")
                .in_("provider", [p for p, v in PROVIDERS.items() if v["category"] == "data"]).execute().data or [])
        return {data_keys.PROVIDERS[r["provider"]]: key for r in rows if (key := decrypt_config(r["secret_ref"]).get("api_key"))}
    except Exception as exc:  # their keys are an addition: a failed read must not stop the lookup
        logger.warning("customer data keys unavailable: %s", type(exc).__name__)
        return {}


def post_slack(cfg: dict, text: str) -> bool:
    """Blocking. An incoming webhook address, or a bot token with a channel."""
    url = str(cfg.get("webhook_url") or "")
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # strangers' names must not ping or link
    try:
        if url:
            return url.startswith("https://hooks.slack.com/") and httpx.post(url, json={"text": text}, timeout=10).status_code == 200
        if cfg.get("access_token") and cfg.get("channel"):
            r = httpx.post("https://slack.com/api/chat.postMessage", json={"channel": cfg["channel"], "text": text},
                           headers={"Authorization": f"Bearer {cfg['access_token']}"}, timeout=10)
            return bool(r.json().get("ok"))
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("slack message not sent: %s", type(exc).__name__)
    return False


def send_slack(tenant_id: str, text: str) -> bool:
    row = select_connection(tenant_id, "slack")
    return bool(row) and post_slack(_config(row), text)


CRM_IMPORT = ("hubspot", "salesforce", "pipedrive", "close", "gohighlevel")


def pull_contacts(tenant_id: str, connection_id: str, limit: int = 5000) -> list[dict]:
    """Read the customer's existing contacts, so they are never sold back to them. Blocking."""
    row = select_connection_by_id(tenant_id, connection_id)
    if not row or row.get("provider") not in CRM_IMPORT:
        raise ValueError("Connect HubSpot, Salesforce, Pipedrive, Close or GoHighLevel first")
    cfg, provider, out = _config(row), row["provider"], []

    def add(email, name, phone, title, company) -> None:
        out.append({"email": (email or "").strip(), "name": (name or "").strip(), "phone": (phone or "").strip(),
                    "title": (title or "").strip(), "company": (company or "").strip()})

    def first(items, key):
        return next((i.get(key) for i in items or [] if i.get(key)), "")

    with httpx.Client(timeout=30, follow_redirects=False) as c:
        def get(url, **kwargs) -> dict:
            r = c.get(url, **kwargs)
            if r.status_code != 200:
                raise ValueError(f"{PROVIDERS[provider]['name']} refused the request (HTTP {r.status_code})")
            return r.json() or {}

        token = {"Authorization": f"Bearer {cfg.get('access_token')}"}
        if provider == "hubspot":
            after = None
            while len(out) < limit:
                page = get("https://api.hubapi.com/crm/v3/objects/contacts", headers=token,
                           params={"limit": 100, "properties": "email,firstname,lastname,phone,jobtitle,company", **({"after": after} if after else {})})
                for x in page.get("results") or []:
                    p = x.get("properties") or {}
                    add(p.get("email"), f"{p.get('firstname') or ''} {p.get('lastname') or ''}", p.get("phone"), p.get("jobtitle"), p.get("company"))
                after = ((page.get("paging") or {}).get("next") or {}).get("after")
                if not after:
                    break
        elif provider == "salesforce":
            base = _public(str(cfg.get("instance_url") or "").rstrip("/"))  # checked again: DNS can change after saving
            path, params = "/services/data/v60.0/query", {"q": "SELECT FirstName,LastName,Email,Phone,Title,Account.Name FROM Contact"}
            while path and len(out) < limit:
                page = get(base + path, headers=token, params=params)
                for x in page.get("records") or []:
                    add(x.get("Email"), f"{x.get('FirstName') or ''} {x.get('LastName') or ''}", x.get("Phone"), x.get("Title"), (x.get("Account") or {}).get("Name"))
                path, params = page.get("nextRecordsUrl"), None
                if path and not path.startswith("/"):
                    break
        elif provider == "pipedrive":
            start = 0
            while start is not None and len(out) < limit:
                page = get("https://api.pipedrive.com/v1/persons", params={"start": start, "limit": 100, "api_token": cfg.get("api_key")})
                for x in page.get("data") or []:
                    add(first(x.get("email"), "value"), x.get("name"), first(x.get("phone"), "value"), x.get("job_title"), x.get("org_name"))
                more = (page.get("additional_data") or {}).get("pagination") or {}
                start = more.get("next_start") if more.get("more_items_in_collection") else None
        elif provider == "close":
            skip = 0
            while len(out) < limit:
                page = get("https://api.close.com/api/v1/lead/", params={"_skip": skip, "_limit": 100}, auth=(cfg.get("api_key") or "", ""))
                for lead in page.get("data") or []:
                    for x in lead.get("contacts") or []:
                        add(first(x.get("emails"), "email"), x.get("name"), first(x.get("phones"), "phone"), x.get("title"), lead.get("display_name"))
                skip += 100
                if not page.get("has_more"):
                    break
        else:
            host = "https://services.leadconnectorhq.com/"
            url, params = host + "contacts/", {"locationId": cfg.get("location_id"), "limit": 100}
            while url and len(out) < limit:
                page = get(url, headers={**token, "Version": "2021-07-28"}, params=params)
                for x in page.get("contacts") or []:
                    add(x.get("email"), x.get("contactName") or f"{x.get('firstName') or ''} {x.get('lastName') or ''}", x.get("phone"), "", x.get("companyName"))
                url, params = (page.get("meta") or {}).get("nextPageUrl"), None
                if url and not url.startswith(host):  # the token only ever goes to their API
                    break
    return out[:limit]


def select_connection_by_id(tenant_id: str, connection_id: str) -> dict | None:
    rows = (_sb().table("integration_connections").select("*").eq("tenant_id", tenant_id).eq("id", connection_id).eq("status", "connected")
            .limit(1).execute().data or [])
    return rows[0] if rows else None


async def test_connection(row: dict) -> dict:
    provider = row.get("provider")
    try:
        cfg = _config(row)
        if provider == "smtp":
            import smtplib
            def login() -> None:
                port = int(cfg.get("port") or 587)
                context = ssl.create_default_context()
                with (smtplib.SMTP_SSL(cfg["host"], port, timeout=15, context=context) if port == 465 else smtplib.SMTP(cfg["host"], port, timeout=15)) as s:
                    if port != 465:
                        s.starttls(context=context)
                    s.login(cfg["user"], cfg["password"])
            await asyncio.to_thread(login)
            return {"ok": True, "message": "Signed in to the mailbox"}
        auth = cfg.get("access_token") or cfg.get("api_key")
        if PROVIDERS.get(provider, {}).get("category") == "data":
            if provider in ("peopledatalabs", "google_places", "apollo") and provider not in data_keys._ACCOUNT:
                return {"ok": bool(cfg.get("api_key")), "message": "Saved. This provider has no free test, so the key is tried on your first lookup."}
            got = await asyncio.to_thread(data_keys.check_key, provider, cfg.get("api_key") or "")
            return {"ok": got["ok"], "message" if got["ok"] else "error": got["detail"]}
        if provider == "slack" and cfg.get("webhook_url"):
            sent = await asyncio.to_thread(post_slack, cfg, "Acelune is connected to this channel.")
            return {"ok": sent, **({"message": "Sent a test message"} if sent else {"error": "Slack refused the webhook address"})}
        if provider == "twilio":
            r = await asyncio.to_thread(httpx.get, f"https://api.twilio.com/2010-04-01/Accounts/{quote(str(cfg.get('account_sid') or ''), safe='')}.json",
                                        auth=(str(cfg.get("account_sid") or ""), str(cfg.get("auth_token") or "")), timeout=12)
            return {"ok": r.status_code == 200, **({"message": "Signed in to Twilio"} if r.status_code == 200 else {"error": "Twilio refused the account"})}
        if provider in ("caldav", "ics"):
            now = datetime.now(timezone.utc)
            found = await asyncio.to_thread(calendar_busy, row, now, now.replace(year=now.year + 1), "UTC")
            return {"ok": True, "message": f"Calendar read: {len(found)} busy times in the next year"}
        async with httpx.AsyncClient(timeout=12, follow_redirects=False) as c:
            if provider == "google_calendar":
                r = await c.get("https://www.googleapis.com/calendar/v3/users/me/calendarList?maxResults=1", headers={"Authorization": f"Bearer {auth}"})
            elif provider == "gmail":
                r = await c.get("https://gmail.googleapis.com/gmail/v1/users/me/profile", headers={"Authorization": f"Bearer {auth}"})
            elif provider == "google_drive":
                r = await c.get("https://www.googleapis.com/drive/v3/about?fields=user", headers={"Authorization": f"Bearer {auth}"})
            elif provider == "google_sheets":
                # The API has no list of spreadsheets; ask Google whether the token is good instead.
                r = await c.post("https://oauth2.googleapis.com/tokeninfo", data={"access_token": auth})
            elif provider in ("outlook", "microsoft_calendar", "microsoft_teams"):
                endpoint = {"outlook":"https://graph.microsoft.com/v1.0/me", "microsoft_calendar":"https://graph.microsoft.com/v1.0/me/calendar", "microsoft_teams":"https://graph.microsoft.com/v1.0/me/joinedTeams"}[provider]
                r = await c.get(endpoint, headers={"Authorization": f"Bearer {auth}"})
            elif provider == "slack":
                r = await c.get("https://slack.com/api/auth.test", headers={"Authorization": f"Bearer {auth}"})
            elif provider == "hubspot":
                r = await c.get("https://api.hubapi.com/crm/v3/objects/companies?limit=1", headers={"Authorization": f"Bearer {auth}"})
            elif provider == "salesforce":
                base = (cfg.get("instance_url") or "").rstrip("/")
                if not base: return {"ok": False, "error": "Salesforce instance URL is required"}
                r = await c.get(f"{_public(base)}/services/data/", headers={"Authorization": f"Bearer {cfg.get('access_token')}"})
            elif provider == "pipedrive":
                r = await c.get("https://api.pipedrive.com/v1/users/me", params={"api_token": cfg["api_key"]})
            elif provider == "close":
                r = await c.get("https://api.close.com/api/v1/me/", auth=(cfg["api_key"], ""))
            elif provider == "gohighlevel":
                location_id = str(cfg.get("location_id") or "").strip()
                if not location_id or not cfg.get("access_token"):
                    return {"ok": False, "error": "GoHighLevel location and access token are required"}
                r = await c.get(
                    f"https://services.leadconnectorhq.com/locations/{location_id}",
                    headers={"Authorization": f"Bearer {cfg['access_token']}", "Version": "2021-07-28"},
                )
            elif provider == "calcom":
                r = await c.get("https://api.cal.com/v1/me", headers={"Authorization": f"Bearer {cfg['api_key']}"})
            elif provider == "clickup":
                r = await c.get("https://api.clickup.com/api/v2/user", headers={"Authorization": cfg["api_key"]})
            elif provider == "linear":
                r = await c.post("https://api.linear.app/graphql", headers={"Authorization": cfg["api_key"]}, json={"query":"query { viewer { id } }"})
            elif provider == "notion":
                r = await c.get("https://api.notion.com/v1/users/me", headers={"Authorization": f"Bearer {cfg['api_key']}", "Notion-Version":"2022-06-28"})
            elif provider == "airtable":
                r = await c.get("https://api.airtable.com/v0/meta/whoami", headers={"Authorization": f"Bearer {cfg['api_key']}"})
            elif provider == "asana":
                r = await c.get("https://app.asana.com/api/1.0/users/me", headers={"Authorization": f"Bearer {cfg['api_key']}"})
            elif provider in ("webhook", "zapier", "make", "n8n", "generic_http"):
                url = str(cfg.get("url") or cfg.get("health_url") or "").strip()
                if not url: return {"ok": False, "error": "URL is required"}
                from app.integrations.prod.net_safety import assert_public_url
                reason = await assert_public_url(url)
                if reason: return {"ok": False, "error": f"unsafe connector URL: {reason}"}
                headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else {}
                r = await c.get(url, headers=headers)
            else:
                return {"ok": False, "error": "Provider adapter not configured"}
        ok = r.status_code < 400
        return {"ok": ok, "status_code": r.status_code, "message": "Connection healthy" if ok else "Connection failed"}
    except Exception as e:
        from app.integrations.prod.crm_delivery import redact_error
        return {"ok": False, "error": redact_error(e) or "connection test failed"}


OAUTH_PROVIDERS = {
    "google_calendar": {"authorize":"https://accounts.google.com/o/oauth2/v2/auth","token":"https://oauth2.googleapis.com/token","client_id_env":"GOOGLE_OAUTH_CLIENT_ID","client_secret_env":"GOOGLE_OAUTH_CLIENT_SECRET","redirect_env":"GOOGLE_OAUTH_REDIRECT_URI","scope":"https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/calendar.readonly","access_type":"offline","prompt":"consent"},
    "gmail": {"authorize":"https://accounts.google.com/o/oauth2/v2/auth","token":"https://oauth2.googleapis.com/token","client_id_env":"GOOGLE_OAUTH_CLIENT_ID","client_secret_env":"GOOGLE_OAUTH_CLIENT_SECRET","redirect_env":"GOOGLE_OAUTH_REDIRECT_URI","scope":"https://www.googleapis.com/auth/gmail.modify","access_type":"offline","prompt":"consent"},
    "google_drive": {"authorize":"https://accounts.google.com/o/oauth2/v2/auth","token":"https://oauth2.googleapis.com/token","client_id_env":"GOOGLE_OAUTH_CLIENT_ID","client_secret_env":"GOOGLE_OAUTH_CLIENT_SECRET","redirect_env":"GOOGLE_OAUTH_REDIRECT_URI","scope":"https://www.googleapis.com/auth/drive.readonly","access_type":"offline","prompt":"consent"},
    "google_sheets": {"authorize":"https://accounts.google.com/o/oauth2/v2/auth","token":"https://oauth2.googleapis.com/token","client_id_env":"GOOGLE_OAUTH_CLIENT_ID","client_secret_env":"GOOGLE_OAUTH_CLIENT_SECRET","redirect_env":"GOOGLE_OAUTH_REDIRECT_URI","scope":"https://www.googleapis.com/auth/spreadsheets","access_type":"offline","prompt":"consent"},
    "outlook": {"authorize":"https://login.microsoftonline.com/common/oauth2/v2.0/authorize","token":"https://login.microsoftonline.com/common/oauth2/v2.0/token","client_id_env":"MICROSOFT_CLIENT_ID","client_secret_env":"MICROSOFT_CLIENT_SECRET","redirect_env":"MICROSOFT_OAUTH_REDIRECT_URI","scope":"offline_access openid profile email User.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite","response_mode":"query"},
    "microsoft_calendar": {"authorize":"https://login.microsoftonline.com/common/oauth2/v2.0/authorize","token":"https://login.microsoftonline.com/common/oauth2/v2.0/token","client_id_env":"MICROSOFT_CLIENT_ID","client_secret_env":"MICROSOFT_CLIENT_SECRET","redirect_env":"MICROSOFT_OAUTH_REDIRECT_URI","scope":"offline_access openid profile email Calendars.ReadWrite","response_mode":"query"},
    "microsoft_teams": {"authorize":"https://login.microsoftonline.com/common/oauth2/v2.0/authorize","token":"https://login.microsoftonline.com/common/oauth2/v2.0/token","client_id_env":"MICROSOFT_CLIENT_ID","client_secret_env":"MICROSOFT_CLIENT_SECRET","redirect_env":"MICROSOFT_OAUTH_REDIRECT_URI","scope":"offline_access openid profile email Team.ReadBasic.All","response_mode":"query"},
    "hubspot": {"authorize":"https://app.hubspot.com/oauth/authorize","token":"https://api.hubapi.com/oauth/v1/token","client_id_env":"HUBSPOT_CLIENT_ID","client_secret_env":"HUBSPOT_CLIENT_SECRET","redirect_env":"HUBSPOT_OAUTH_REDIRECT_URI","scope":"crm.objects.contacts.read crm.objects.contacts.write crm.objects.companies.read crm.objects.companies.write crm.objects.deals.read crm.objects.deals.write"},
    "salesforce": {"authorize":"https://login.salesforce.com/services/oauth2/authorize","token":"https://login.salesforce.com/services/oauth2/token","client_id_env":"SALESFORCE_CLIENT_ID","client_secret_env":"SALESFORCE_CLIENT_SECRET","redirect_env":"SALESFORCE_OAUTH_REDIRECT_URI","scope":"api refresh_token offline_access"},
    "gohighlevel": {"authorize":"https://marketplace.gohighlevel.com/oauth/chooselocation","token":"https://services.leadconnectorhq.com/oauth/token","client_id_env":"GHL_CLIENT_ID","client_secret_env":"GHL_CLIENT_SECRET","redirect_env":"GHL_OAUTH_REDIRECT_URI","scope":"contacts.readonly contacts.write opportunities.readonly opportunities.write calendars.readonly calendars.write"},
}


def oauth_config(provider: str) -> dict:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta:
        raise ValueError("OAuth is not configured for this provider")
    client_id = os.getenv(meta["client_id_env"], "")
    client_secret = os.getenv(meta["client_secret_env"], "")
    redirect = os.getenv(meta["redirect_env"], "")
    if not client_id or not client_secret or not redirect:
        raise RuntimeError(f"Missing OAuth environment for {provider}")
    return {**meta, "client_id":client_id, "client_secret":client_secret, "redirect_uri":redirect}
