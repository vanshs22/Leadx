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
    "Accept-Encoding": "gzip, deflate, br",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
}
PROXIED_HEADERS = {
    **CHROME_HEADERS,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
_BINARY_PREFIXES = ("image/", "audio/", "video/", "font/")
_BINARY_TYPES = (
    "application/pdf", "application/zip", "application/octet-stream", "application/gzip",
    "application/x-tar", "application/vnd.ms-excel",
)
_BINARY_EXT = (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".mp4", ".mp3", ".zip", ".gz", ".woff", ".woff2")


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


def _headers_for(proxy: Optional[str]) -> dict:
    return dict(PROXIED_HEADERS if proxy else CHROME_HEADERS)


def _header_map(headers) -> dict[str, str]:
    return {str(k): str(v) for k, v in dict(headers or {}).items()}


def _content_type(headers: Optional[dict]) -> str:
    for key, value in (headers or {}).items():
        if str(key).lower() == "content-type":
            return str(value).split(";", 1)[0].strip().lower()
    return ""


def _is_binary_type(ctype: str) -> bool:
    if not ctype:
        return False
    if ctype.startswith(_BINARY_PREFIXES) or ctype in _BINARY_TYPES:
        return True
    return False


def _looks_binary_url(url: str) -> bool:
    path = (url or "").split("?", 1)[0].lower()
    return path.endswith(_BINARY_EXT)


def _proxy_max_bytes() -> int:
    try:
        from app.integrations.prod.proxy_pool import proxy_max_bytes
        return proxy_max_bytes()
    except Exception:
        return 2_000_000


def _decode_body(raw: bytes, encoding: Optional[str] = None) -> str:
    return (raw or b"").decode(encoding or "utf-8", "ignore")


def _guard_proxied(url: str, proxy: Optional[str], status: Optional[int], headers: dict, html: str, method: str) -> dict:
    if not proxy:
        return _result(ok=bool(status is not None and status < 400), html=html, status=status, headers=headers, method=method)
    if _is_binary_type(_content_type(headers)):
        return _result(ok=False, html="", status=status, headers=headers, error="binary_skipped", method=method)
    cap = _proxy_max_bytes()
    body = html or ""
    encoded = body.encode("utf-8", "ignore")
    if len(encoded) > cap:
        body = encoded[:cap].decode("utf-8", "ignore")
    return _result(ok=bool(status is not None and status < 400), html=body, status=status, headers=headers, method=method)


async def _curl_cffi_fetch(url: str, proxy: Optional[str], timeout: float, follow_redirects: bool) -> dict:
    from curl_cffi.requests import AsyncSession
    kwargs = {
        "impersonate": "chrome",
        "timeout": timeout,
        "allow_redirects": follow_redirects,
        "headers": _headers_for(proxy),
    }
    if proxy:
        kwargs["proxy"] = proxy
    async with AsyncSession() as session:
        if proxy:
            async with session.stream("GET", url, **kwargs) as response:
                status = int(response.status_code)
                headers = _header_map(response.headers)
                if _is_binary_type(_content_type(headers)):
                    return _result(ok=False, html="", status=status, headers=headers, error="binary_skipped", method="curl_cffi")
                cap = _proxy_max_bytes()
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_content():
                    if not chunk:
                        continue
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= cap:
                        break
                html = _decode_body(b"".join(chunks)[:cap], getattr(response, "charset", None))
                return _result(ok=status < 400, html=html, status=status, headers=headers, method="curl_cffi")
        response = await session.get(url, **kwargs)
    status = int(response.status_code)
    html = response.text or ""
    headers = _header_map(response.headers)
    return _result(ok=status < 400, html=html, status=status, headers=headers, method="curl_cffi")


async def _scrapling_fetch(url: str, proxy: Optional[str], timeout: float, follow_redirects: bool) -> dict:
    try:
        from scrapling.fetchers import AsyncFetcher
    except ImportError:
        from scrapling import AsyncFetcher
    fetcher = AsyncFetcher(auto_match=False)
    page = await fetcher.get(
        url, timeout=timeout, follow_redirects=follow_redirects, stealthy_headers=True,
        proxy=proxy, headers=_headers_for(proxy),
    )
    status = getattr(page, "status", None)
    html = getattr(page, "html", "") or getattr(page, "body", "") or ""
    html = html.decode("utf-8", "ignore") if isinstance(html, (bytes, bytearray)) else str(html)
    headers = dict(getattr(page, "headers", None) or {})
    code = int(status) if status is not None else None
    return _guard_proxied(url, proxy, code, headers, html, "scrapling")


async def _httpx_fetch(url: str, proxy: Optional[str], timeout: float, follow_redirects: bool) -> dict:
    import httpx
    client_kwargs = {"timeout": timeout, "headers": _headers_for(proxy), "follow_redirects": follow_redirects}
    if proxy:
        client_kwargs["proxy"] = proxy
    async with httpx.AsyncClient(**client_kwargs) as client:
        if proxy and hasattr(client, "stream"):
            async with client.stream("GET", url) as response:
                status = int(response.status_code)
                headers = {str(k): str(v) for k, v in response.headers.items()}
                if _is_binary_type(_content_type(headers)):
                    return _result(ok=False, html="", status=status, headers=headers, error="binary_skipped", method="httpx")
                cap = _proxy_max_bytes()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) >= cap:
                        break
                html = _decode_body(bytes(body[:cap]), response.encoding)
                return _result(ok=status < 400, html=html, status=status, headers=headers, method="httpx")
        response = await client.get(url)
        status = int(response.status_code)
        headers = {str(k): str(v) for k, v in response.headers.items()}
        html = response.text or ""
        if proxy:
            return _guard_proxied(url, proxy, status, headers, html, "httpx")
        return _result(ok=status < 400, html=html, status=status, headers=headers, method="httpx")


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
    page = fetcher.fetch(url, headless=True, timeout=max(timeout, 5) * 1000, proxy=proxy, extra_headers=_headers_for(proxy))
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


def _fetch_offline() -> bool:
    try:
        from app.integrations.prod.proxy_pool import _offline_run
        return _offline_run()
    except Exception:
        return bool(os.getenv("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def pick_proxy(url: str) -> Optional[str]:
    try:
        from app.integrations.prod.proxy_pool import explicit_proxy_for_url, proxy_for_url
        return explicit_proxy_for_url(url) or proxy_for_url(url)
    except Exception:
        proxy = (os.getenv("LEADX_DIRECTORY_PROXY") or os.getenv("RESIDENTIAL_PROXY_URL") or "").strip()
        return proxy or None


async def fetch(url: str, proxy: Optional[str] = None, timeout: float = 25.0, follow_redirects: bool = False) -> dict:
    """Fetch ``url`` with Chrome impersonation when available, else httpx."""
    from app.integrations.prod.net_safety import assert_public_url
    blocked = await assert_public_url(url)
    if blocked:
        return _result(ok=False, error=f"blocked:{blocked}", method="blocked")
    if proxy and _looks_binary_url(url):
        return _result(ok=False, error="binary_skipped", method="blocked")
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


def _usable(result: dict) -> bool:
    try:
        from app.integrations.prod.proxy_pool import is_block_status, is_waf_block
        status = result.get("status")
        html = result.get("html") or ""
        waf = is_waf_block(status, result.get("headers"), html, result.get("error") or "")
        return bool(result.get("ok") and html and not is_block_status(status) and not waf)
    except Exception:
        return bool(result.get("ok") and result.get("html"))


async def fetch_for_url(url: str, timeout: float = 25.0, follow_redirects: bool = False) -> dict:
    """Direct Chrome-TLS first when bandwidth saver is on; residential proxy for force domains or after a block."""
    try:
        from app.integrations.prod.proxy_pool import (
            bandwidth_saver_enabled, should_escalate_to_proxy, use_proxy_first,
        )
    except Exception:
        return await fetch(url, timeout=timeout, follow_redirects=follow_redirects)

    proxy = None if _fetch_offline() else pick_proxy(url)
    saver = bandwidth_saver_enabled()
    proxy_first = bool(proxy) and use_proxy_first(url)

    if proxy_first:
        proxied = await fetch(url, proxy=proxy, timeout=timeout, follow_redirects=follow_redirects)
        if _usable(proxied) or not saver:
            return proxied
        direct = await fetch(url, timeout=timeout, follow_redirects=follow_redirects)
        return direct if _usable(direct) else proxied

    direct = await fetch(url, timeout=timeout, follow_redirects=follow_redirects)
    if _usable(direct) or not proxy:
        return direct
    if saver and not should_escalate_to_proxy(
        direct.get("status"), direct.get("headers"), direct.get("html") or "", direct.get("error") or "",
    ):
        return direct
    return await fetch(url, proxy=proxy, timeout=timeout, follow_redirects=follow_redirects)
