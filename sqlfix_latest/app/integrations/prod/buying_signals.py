"""Free, dated reasons to contact a company now: it just opened, its domain is new, or it is hiring.

Each observation carries a source and a date; local_signals.build_signals turns them into decaying signals. Jobs are read only
from boards the company's own website links to, so a namesake's vacancies are never attached.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx

from app.integrations.prod.local_signals import Observation, build_signals, detect_job_postings

logger = logging.getLogger("lead_engine.buying_signals")

NEW_DAYS = 180
_BOARDS = {
    "greenhouse": re.compile(r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([a-z0-9_-]{2,60})", re.I),
    "lever": re.compile(r"jobs\.lever\.co/([a-z0-9_.-]{2,60})", re.I),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([a-z0-9_.%-]{2,60})", re.I),
}
_BOARD_API = {"greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs", "lever": "https://api.lever.co/v0/postings/{}?mode=json&limit=100", "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}"}
_RDAP = {"com": "https://rdap.verisign.com/com/v1/domain/", "net": "https://rdap.verisign.com/net/v1/domain/", "org": "https://rdap.publicinterestregistry.org/rdap/domain/"}
_LD = re.compile(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", re.I | re.S)
_cache: dict[str, tuple[float, Any]] = {}


def hiring_from_html(html: str) -> dict:
    """Job-board links and JobPosting markup found on the company's own pages."""
    boards = []
    for kind, pattern in _BOARDS.items():
        token = next((t for t in pattern.findall(html or "") if t.lower() not in ("embed", "api", "js")), None)
        if token:
            boards.append([kind, token])
    postings = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for x in node:
                walk(x)
        elif isinstance(node, dict):
            if "JobPosting" in str(node.get("@type")) and node.get("title") and node.get("datePosted"):
                postings.append({"title": str(node["title"])[:120], "posted_at": str(node["datePosted"]), "url": node.get("url") if isinstance(node.get("url"), str) else None, "source": "company_website"})
            walk(node.get("@graph"))
    for block in _LD.findall(html or ""):
        try:
            walk(json.loads(block))
        except ValueError:
            continue
    return {k: v for k, v in (("boards", boards), ("postings", postings[:50])) if v}


async def _fetch(client: httpx.AsyncClient, url: str) -> Any:
    r = await client.get(url)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def _cached(url: str) -> Optional[tuple[float, Any]]:
    hit = _cache.get(url)
    return hit if hit and time.monotonic() - hit[0] < 21600 else None


def _remember(url: str, value: Any) -> Any:
    if len(_cache) > 2000:
        _cache.clear()
    _cache[url] = (time.monotonic(), value)
    return value


async def _jobs(client: httpx.AsyncClient, kind: str, token: str) -> list[dict]:
    url = _BOARD_API[kind].format(token)
    if hit := _cached(url):
        return hit[1]
    data = await _fetch(client, url)
    rows = data if isinstance(data, list) else (data or {}).get("jobs") or []
    out = []
    for r in rows:
        when = r.get("first_published") or r.get("updated_at") or r.get("publishedAt") or r.get("createdAt")
        if isinstance(when, (int, float)):
            when = datetime.fromtimestamp(when / 1000, timezone.utc).isoformat()
        out.append({"title": str(r.get("title") or r.get("text") or "")[:120], "posted_at": when, "url": r.get("absolute_url") or r.get("hostedUrl") or r.get("jobUrl"), "source": kind})
    return _remember(url, out)


async def _domain_created(client: httpx.AsyncClient, domain: str) -> Optional[str]:
    parts = (domain or "").lower().removeprefix("www.").split(".")
    base = _RDAP.get(parts[-1]) if len(parts) == 2 else None
    if not base:
        return None
    url = base + ".".join(parts)
    if hit := _cached(url):
        return hit[1]
    data = await _fetch(client, url)
    return _remember(url, next((e.get("eventDate") for e in (data or {}).get("events") or [] if e.get("eventAction") == "registration"), None))


def _age_days(value: Any) -> Optional[float]:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - (when if when.tzinfo else when.replace(tzinfo=timezone.utc))).total_seconds() / 86400
    except ValueError:
        return None


def hiring_observations(postings: list[dict]) -> list[Observation]:
    recent = sorted((p for p in postings if p.get("title") and 0 <= (_age_days(p.get("posted_at")) if _age_days(p.get("posted_at")) is not None else -1) <= 90), key=lambda p: str(p["posted_at"]), reverse=True)
    out: dict[str, Observation] = {}
    for obs in detect_job_postings(recent):
        out.setdefault(obs.type, obs)  # newest per kind: thirty openings are one reason, not thirty
    if recent and not out:
        out["hiring"] = Observation("hiring", recent[0]["posted_at"], recent[0]["source"], recent[0].get("url"), 0.8, {"n": len(recent), "roles": ", ".join(dict.fromkeys(p["title"] for p in recent[:3]))})
    return list(out.values())


async def collect(lead: dict) -> list[dict]:
    """Signals for one lead. Never raises: a source that fails only means one reason fewer."""
    raw = lead.get("raw_extraction") if isinstance(lead.get("raw_extraction"), dict) else {}
    hiring = raw.get("hiring") or {}
    observations: list[Observation] = []
    opened = lead.get("opened_at")
    if opened and (_age_days(opened) or 0) <= NEW_DAYS:
        observations.append(Observation("new_business", opened, "public_licence_record", None, 0.85))
    if os.getenv("LEADX_BUYING_SIGNALS", "1") != "0":
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            tasks = [_jobs(client, k, t) for k, t in hiring.get("boards") or [] if k in _BOARD_API]
            results = await asyncio.gather(_domain_created(client, str(lead.get("website_domain") or "")), *tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                logger.debug("signal source failed: %s", type(r).__name__)
        created = results[0] if isinstance(results[0], str) else None
        if created and (_age_days(created) or 9999) <= NEW_DAYS and not observations:
            observations.append(Observation("new_website", created, "domain_registry", None, 0.7))
        postings = [p for r in results[1:] if isinstance(r, list) for p in r] + list(hiring.get("postings") or [])
        observations += hiring_observations(postings)
    return build_signals(observations)


async def attach(lead: dict) -> dict:
    """Add the signals to the lead, where scoring, the pitch and persistence read them."""
    signals = await collect(lead)
    if signals:
        lead["buying_signals"] = signals
        lead["why_now"] = list(dict.fromkeys([s["text"] for s in signals] + list(lead.get("why_now") or [])))[:8]
    return lead


def rows_for_db(lead_id: str, lead: dict) -> list[dict]:
    expires = (datetime.now(timezone.utc) + timedelta(days=NEW_DAYS)).isoformat()
    return [{"lead_id": str(lead_id), "signal_type": s["signal_type"], "strength": s["strength"], "confidence": s["confidence"], "observed_at": s["observed_at"], "source": s["source"],
             "evidence": s["evidence"], "angle": s["angle"], "text": s["text"], "status": "active", "expires_at": expires} for s in lead.get("buying_signals") or []]
