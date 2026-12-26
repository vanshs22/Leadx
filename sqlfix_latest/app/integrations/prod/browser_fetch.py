"""Browser-grade HTTP fetch for Cloudflare-sensitive directory and enrichment pages.

Prefers curl_cffi Chrome TLS/HTTP2 impersonation, then Scrapling's fetcher, then
plain httpx. Optional packages may be absent; the helper always falls back so
callers keep working. Every URL is checked as public before the request.
Credentials in proxy URLs are never written to logs or error text.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Optional

logger = logging.getLogger("lead_engine.browser_fetch")

CHROME_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
}


def _redact(text: str) -> str:
    try:
        from app.integrations.prod.proxy_pool import redact_text
        return redact_text(text)
    except Exception:
        return "fetch failed"


def _result(*, ok: bool, html: str = "", status: Optional[int] = None, headers: Optional[dict] = None,
            error: Optional[str] = None, method: str = "httpx") -> dict:
    return {
        "ok": ok,
        "html": html or "",
        "status": status,
        "headers": headers or {},
        "error": _redact(error)[:160] if error else None,
        "method": method,
    }


async def _curl_cffi_fetch(url: str, proxy: Optional[str], timeout: float, follow_redirects: bool) -> dict:
    from curl_cffi.requests import AsyncSession
    kwargs = {
        "impersonate": "chrome",
        "timeout": timeout,
        "allow_redirects": follow_redirects,
        "headers": CHROME_HEADERS,
    }
    if proxy:
        kwargs["proxy"] = proxy
    async with AsyncSession() as session:
        response = await session.get(url, **kwargs)
    status = int(response.status_code)
    html = response.text or ""
    headers = {str(k): str(v) for k, v in dict(response.headers or {}).items()}
    return _result(ok=status < 400, html=html if status < 400 else html, status=status, headers=headers, method="curl_cffi")


async def _scrapling_fetch(url: str, proxy: Optional[str], timeout: float, follow_redirects: bool) -> dict:
    try:
        from scrapling.fetchers import AsyncFetcher
    except ImportError:
        from scrapling import AsyncFetcher
    fetcher = AsyncFetcher(auto_match=False)
    page = await fetcher.get(
        url, timeout=timeout, follow_redirects=follow_redirects, stealthy_headers=True,
        proxy=proxy, headers=CHROME_HEADERS,
    )
    status = getattr(page, "status", None)
    html = getattr(page, "html", "") or getattr(page, "body", "") or ""
    html = html.decode("utf-8", "ignore") if isinstance(html, (bytes, bytearray)) else str(html)
    headers = dict(getattr(page, "headers", None) or {})
    code = int(status) if status is not None else None
    return _result(ok=bool(code is not None and code < 400), html=html, status=code, headers=headers, method="scrapling")


async def _httpx_fetch(url: str, proxy: Optional[str], timeout: float, follow_redirects: bool) -> dict:
    import httpx
    client_kwargs = {"timeout": timeout, "headers": CHROME_HEADERS, "follow_redirects": follow_redirects}
    if proxy:
        client_kwargs["proxy"] = proxy
    async with httpx.AsyncClient(**client_kwargs) as client:
        response = await client.get(url)
    status = int(response.status_code)
    return _result(
        ok=status < 400,
        html=response.text or "",
        status=status,
        headers={str(k): str(v) for k, v in response.headers.items()},
        method="httpx",
    )


def _offline_run() -> bool:
    if os.getenv("LOCAL_VALIDATION_MODE", "").lower() in ("1", "true", "yes"):
        return True
    if os.getenv("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    return os.getenv("CI", "").lower() in ("1", "true", "yes")


def _stealth_enabled() -> bool:
    flag = os.getenv("LEADX_STEALTH_BROWSER_FALLBACK", "1").lower()
    if flag in ("0", "false", "no"):
        return False
    return not _offline_run()


def _is_js_challenge(result: dict) -> bool:
    headers = {str(k).lower(): str(v).lower() for k, v in (result.get("headers") or {}).items()}
    html = result.get("html") or ""
    if headers.get("cf-mitigated") == "challenge":
        return True
    if len(html) >= 20000:
        return False
    low = html.lower()
    return "just a moment" in low or "cf-mitigated" in low or "/cdn-cgi/challenge-platform/" in low


def _stealth_fetch_sync(url: str, proxy: Optional[str], timeout: float) -> dict:
    from scrapling.fetchers import StealthyFetcher
    fetcher = StealthyFetcher(auto_match=False)
    page = fetcher.fetch(url, headless=True, timeout=max(timeout, 5) * 1000, proxy=proxy, extra_headers=CHROME_HEADERS)
    status = getattr(page, "status", None)
    html = getattr(page, "html", "") or getattr(page, "body", "") or ""
    html = html.decode("utf-8", "ignore") if isinstance(html, (bytes, bytearray)) else str(html)
    headers = dict(getattr(page, "headers", None) or {})
    code = int(status) if status is not None else None
    return _result(ok=bool(code is not None and code < 400 and not _is_js_challenge({"html": html, "headers": headers})),
                   html=html, status=code, headers=headers, method="stealthy")


async def _maybe_stealth(url: str, proxy: Optional[str], timeout: float, current: dict) -> dict:
    if not _stealth_enabled() or not _is_js_challenge(current):
        return current
    try:
        stealth = await asyncio.to_thread(_stealth_fetch_sync, url, proxy, timeout)
        if stealth.get("ok") and stealth.get("html"):
            return stealth
    except Exception as exc:
        logger.info("stealth browser fallback skipped: %s", type(exc).__name__)
    return current


async def fetch(url: str, proxy: Optional[str] = None, timeout: float = 25.0, follow_redirects: bool = False) -> dict:
    """Fetch ``url`` with Chrome impersonation when available, else httpx."""
    from app.integrations.prod.net_safety import assert_public_url
    blocked = await assert_public_url(url)
    if blocked:
        return _result(ok=False, error=f"blocked:{blocked}", method="blocked")
    errors: list[str] = []
    for name, fn in (("curl_cffi", _curl_cffi_fetch), ("scrapling", _scrapling_fetch), ("httpx", _httpx_fetch)):
        try:
            result = await fn(url, proxy, timeout, follow_redirects)
            return await _maybe_stealth(url, proxy, timeout, result)
        except ImportError:
            continue
        except Exception as exc:
            errors.append(_redact(f"{name}:{type(exc).__name__}:{exc}")[:80])
            logger.info("browser fetch %s failed: %s", name, type(exc).__name__)
            continue
    return _result(ok=False, error="; ".join(errors) or "fetch failed", method="none")
