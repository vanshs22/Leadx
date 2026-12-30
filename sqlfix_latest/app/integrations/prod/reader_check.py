"""Prove each configured page reader really works on this machine. A browser that cannot start used to fail on every site with only a log line.

Reads a page served by this process on loopback, so the result does not depend on any outside website. Lead websites never pass through here:
the public-address checks of fetch_engine and enricher are untouched.
``python -m app.integrations.prod.reader_check`` prints the result and exits 1 if a configured reader is broken."""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time

from app.integrations.prod import egress

logger = logging.getLogger("lead_engine.reader_check")
_STATIC, _RENDERED = "plain-reader-ok", "script-reader-ok"
# Normal page length and structure: Crawl4AI reports a very small page as a block page.
_TEXT = "".join(f"<h2>Section {n}</h2><p>This page is written by Acelune to prove that a reader can open a page and return its text.</p>" for n in range(40))
_PAGE = f"<html><head><title>Acelune reader check</title></head><body><main><h1>Reader check</h1>{_TEXT}</main><p>{_STATIC}</p><p id=x></p><script>document.getElementById('x').textContent=['script','reader','ok'].join('-')</script></body></html>"


async def _serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: {len(_PAGE)}\r\nConnection: close\r\n\r\n{_PAGE}".encode())
        await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass  # the browser opens and drops spare connections
    finally:
        writer.close()


async def _direct(url: str) -> str:
    import httpx
    async with egress.client(trust_env=False) as client:
        return (await client.get(url)).text


async def _scrapling(url: str) -> str:
    try:
        from scrapling.fetchers import AsyncFetcher
    except ImportError:
        from scrapling import AsyncFetcher
    page = await AsyncFetcher(auto_match=False).get(url, timeout=10, stealthy_headers=False)
    body = getattr(page, "html", "") or getattr(page, "body", "") or ""
    return body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)


async def _browser(url: str) -> str:
    from app.integrations.prod.fetch_engine import Engine
    engine = Engine()  # own instance: closing it cannot disturb a crawl in progress
    try:
        page = await (await engine._get_browser()).new_page()
        await page.goto(url, wait_until="load", timeout=20000)
        return await page.content()
    finally:
        await engine.close()


async def _crawl4ai(url: str) -> str:
    from app.integrations.prod.enricher import crawl4ai_browser_config, ensure_crawl4ai_dir
    ensure_crawl4ai_dir()
    from crawl4ai import AsyncWebCrawler, CacheMode, CrawlerRunConfig
    async with AsyncWebCrawler(config=crawl4ai_browser_config(), verbose=False) as crawler:
        res = await crawler.arun(url=url, config=CrawlerRunConfig(wait_until="load", page_timeout=20000, cache_mode=CacheMode.BYPASS))
        if not res.success:
            raise RuntimeError(res.error_message or "crawl failed")
        return res.html or ""


_READERS = {"direct": (_direct, _STATIC), "scrapling": (_scrapling, _STATIC), "browser": (_browser, _RENDERED), "crawl4ai": (_crawl4ai, _RENDERED)}


async def check_readers(readers: dict | None = None) -> dict[str, dict]:
    """{reader: {ok, ms, error}} for every reader that is switched on. Firecrawl is not covered: it cannot reach this process's loopback page."""
    from app.integrations.prod.fetch_engine import _enabled_providers
    out: dict[str, dict] = {}
    server = await asyncio.start_server(_serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
    try:
        for name, (read, marker) in (readers or _READERS).items():
            if name not in _enabled_providers():
                continue
            t0, error = time.monotonic(), None
            try:
                if marker not in await asyncio.wait_for(read(url), timeout=45):
                    error = "page came back without its text"
            except ModuleNotFoundError as exc:
                error = f"not installed: {exc.name}"
            except Exception as exc:
                error = f"{type(exc).__name__}: {str(exc).strip().splitlines()[0] if str(exc).strip() else 'no detail'}"[:300]
            out[name] = {"ok": error is None, "ms": round((time.monotonic() - t0) * 1000), "error": error}
    finally:
        server.close()
    return out


async def check_and_report() -> None:
    """Worker startup: store the result for the admin health page and alert on a broken reader. Never stops the worker."""
    try:
        from app.integrations.prod.notifications import notify
        from app.integrations.prod.platform_control import provider_observation
        results = await check_readers()
        for name, r in results.items():
            await asyncio.to_thread(provider_observation, f"reader:{name}", "self_test", ok=r["ok"], latency_ms=r["ms"], error=r["error"])
        broken = {n: r["error"] for n, r in results.items() if not r["ok"]}
        if broken:
            logger.error("page readers broken: %s", broken)
            await notify(scope="admin", kind="reader_broken", severity="critical", title=f"Page reader not working: {', '.join(broken)}",
                         body="; ".join(f"{n}: {e}" for n, e in broken.items()), link="/admin/scale")
    except Exception as exc:
        logger.warning("reader self-test did not finish: %s", type(exc).__name__)


if __name__ == "__main__":
    found = asyncio.run(check_readers())
    print(json.dumps(found, indent=1))
    sys.exit(0 if found and all(r["ok"] for r in found.values()) else 1)
