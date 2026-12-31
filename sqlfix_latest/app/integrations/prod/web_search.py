"""Web search for discovery: self-hosted SearXNG first, Serper only as a paid fallback.

Every caller gets *all* results from up to ``max_pages`` result pages, not a single page.
Paging stops when a page is empty or adds no new URL.

Env:
  SEARXNG_URL               base URL of a SearXNG instance with the json format enabled
  LEADX_SEARCH_MAX_PAGES    SearXNG pages per query at most (default 50); paging ends earlier when nothing new comes
  LEADX_SEARCH_PAID_FALLBACK  1 (default) lets Serper fill in when SearXNG returned nothing
  LEADX_SEARCH_PAID_MAX_PAGES Serper pages per query when used (default 1, credits are scarce)
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.integrations.prod.key_pool import with_key_rotation

logger = logging.getLogger("lead_engine.web_search")

SERPER_SEARCH = "https://google.serper.dev/search"


def norm_url(url: str) -> str:
    p = urlsplit((url or "").strip())
    return urlunsplit((p.scheme.lower(), p.netloc.lower().removeprefix("www."), p.path.rstrip("/"), p.query, ""))


class Results(list):
    """Search rows, plus where the reading stopped: ``next_page`` is None at the end, ``pages`` is how many were asked."""
    next_page: Optional[int] = None
    pages: int = 0
    paid: bool = False


def searxng_url() -> str:
    return (os.getenv("SEARXNG_URL") or "").strip().rstrip("/")


_searx_state: dict = {}


def _searxng_gate() -> asyncio.Semaphore:
    """At most LEADX_SEARXNG_CONCURRENCY (default 2) requests in flight: bursts make the engines behind it refuse."""
    loop = asyncio.get_running_loop()
    if _searx_state.get("loop") is not loop:
        _searx_state.update(loop=loop, sem=asyncio.Semaphore(int(os.getenv("LEADX_SEARXNG_CONCURRENCY") or "2")))
    return _searx_state["sem"]


async def searxng_search(query: str, max_pages: Optional[int] = None, *, strict: bool = False, start_page: int = 1) -> Results:
    """Page after page until one brings nothing new; ``max_pages`` only stops an endless list.
    ``strict`` raises when the service fails or its engines all refuse, so that is not remembered as "nothing found"."""
    base = searxng_url()
    q = (query or "").strip()
    out = Results()
    if not base or len(q) < 2:
        return out
    pages = max_pages or int(os.getenv("LEADX_SEARCH_MAX_PAGES", "50"))
    seen: set[str] = set()
    async with httpx.AsyncClient(timeout=float(os.getenv("SEARXNG_TIMEOUT", "30"))) as client:
        for page in range(start_page, start_page + max(1, pages)):
            out.pages += 1
            try:
                for attempt in (1, 2):
                    async with _searxng_gate():
                        r = await client.get(f"{base}/search", params={"q": q, "format": "json", "pageno": page})
                    r.raise_for_status()
                    data = r.json() or {}
                    rows = data.get("results") or []
                    if rows or not data.get("unresponsive_engines"):
                        break
                    if attempt == 2:  # refused is not the end; the proxy gives the retry another address
                        raise RuntimeError("the search engines did not answer")
                    await asyncio.sleep(float(os.getenv("LEADX_SEARCH_RETRY_SECONDS", "3")))
            except Exception as exc:
                if strict and page == start_page:
                    raise
                logger.warning("searxng page %s failed: %s", page, type(exc).__name__)
                out.next_page = page
                break
            fresh = 0
            for row in rows:
                link = row.get("url") or ""
                key = norm_url(link)
                if not link.startswith("http") or key in seen:
                    continue
                seen.add(key)
                fresh += 1
                out.append({"title": row.get("title") or "", "link": link,
                            "snippet": row.get("content") or "", "engine": row.get("engine") or "searxng"})
            if not fresh:
                break
        else:
            out.next_page = start_page + max(1, pages)
    return out


_serper_state: dict = {}


def _serper_gate() -> asyncio.Semaphore:
    """At most SERPER_CONCURRENCY (default 4) searches in flight per event loop."""
    loop = asyncio.get_running_loop()
    if _serper_state.get("loop") is not loop:
        _serper_state.update(loop=loop, sem=asyncio.Semaphore(int(os.getenv("SERPER_CONCURRENCY", "4"))), client=None)
    return _serper_state["sem"]


def _serper_spacing() -> float:
    return float(os.getenv("SERPER_SPACING_MS", "120")) / 1000


def _serper_client() -> httpx.AsyncClient:
    if _serper_state.get("client") is None:
        _serper_state["client"] = httpx.AsyncClient(limits=httpx.Limits(max_connections=16, max_keepalive_connections=8))
    return _serper_state["client"]


async def serper_search(query: str, max_pages: int = 1, *, strict: bool = False, start_page: int = 1) -> Results:
    """``strict`` raises when the service fails, for callers that must tell a failure from an empty answer."""
    q = (query or "").strip()
    out = Results()
    out.paid = True
    if len(q) < 2:
        return out
    seen: set[str] = set()
    for page in range(start_page, start_page + max(1, max_pages)):
        out.pages += 1
        async def _call(api_key: str, _page: int = page) -> list[dict]:
            # Paced and retried here so a burst of concurrent leads is not read as a quota error (which would cool the key for 30 min).
            for attempt in range(3):
                async with _serper_gate():
                    await asyncio.sleep(_serper_spacing())
                    url = (os.getenv("SERPER_BASE_URL") or "").rstrip("/") + "/search" if os.getenv("SERPER_BASE_URL") else SERPER_SEARCH
                    r = await _serper_client().post(url, headers={"X-API-KEY": api_key},
                                                    json={"q": q, "num": 10, "page": _page}, timeout=25)
                if r.status_code == 429 and attempt < 2:
                    await asyncio.sleep(1.0 + attempt)
                    continue
                r.raise_for_status()
                return (r.json() or {}).get("organic") or []
            return []
        try:
            rows = await with_key_rotation("serper", _call)
        except Exception as exc:
            logger.warning("serper search failed: %s", type(exc).__name__)
            if strict and page == start_page:
                raise
            out.next_page = page
            break
        fresh = 0
        for row in rows:
            key = norm_url(row.get("link") or "")
            if key and key not in seen:
                seen.add(key)
                fresh += 1
                out.append({**row, "snippet": row.get("snippet") or ""})
        if not fresh:
            break
    else:
        out.next_page = start_page + max(1, max_pages)
    return out


async def web_search(query: str, max_pages: Optional[int] = None) -> list[dict]:
    """SearXNG pages first; Serper only when SearXNG is unset/empty and the fallback is allowed."""
    rows = await searxng_search(query, max_pages)
    if rows or os.getenv("LEADX_SEARCH_PAID_FALLBACK", "1") == "0":
        return rows
    return await serper_search(query, max_pages or int(os.getenv("LEADX_SEARCH_PAID_MAX_PAGES", "1")))
