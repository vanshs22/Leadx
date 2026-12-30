"""Every visit to someone else's site goes through the paid proxy when one is set up, and direct only when none is.

A proxy that is set up but unusable (gateway not reachable, login refused, traffic or daily cap used up) raises
``ProxyDown``: there is never a silent switch to the server's own address. Each website gets its own exit address, and a
new one after it refuses us.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import logging
import os
import secrets
import time
from datetime import date
from typing import Optional
from urllib.parse import unquote, urlsplit

import httpx

from app.integrations.prod import geonix_client

logger = logging.getLogger("lead_engine.egress")

# Limited by our own key or account, not by address; or so large that they would use up the proxy traffic.
_DIRECT = frozenset({
    "google.serper.dev", "api.serper.dev", "api.firecrawl.dev", "api.apollo.io", "api.hunter.io", "data.decodo.com",
    "places.googleapis.com", "maps.googleapis.com", "places-api.foursquare.com", "api.foursquare.com", "lookups.twilio.com",
    "api.company-information.service.gov.uk", "api.groq.com", "api.openai.com", "api.anthropic.com", "geonix.com",
    "api.peopledatalabs.com", "app.fullenrich.com",
    "overturemaps-us-west-2.s3.us-west-2.amazonaws.com", "stac.overturemaps.org", "download.geofabrik.de",
    "data.commoncrawl.org", "index.commoncrawl.org",
})
_OWN_SERVICES = ("SEARXNG_URL", "FIRECRAWL_API_URL", "SUPABASE_URL")
_REFUSED = frozenset({403, 429, 503})
_PAUSE_SECONDS = 300
_ALERT_EVERY = 6 * 3600
_LOW_BYTES = 300 * 1024 * 1024
_MAX_POOLS = 512
_alerted: dict[str, float] = {}
_ssl_context = None
_salt = secrets.token_hex(4)
_refusals: dict[str, int] = {}
_down_until = 0.0
_used: dict = {"day": None, "bytes": 0}
_tasks: set = set()


class ProxyDown(httpx.TransportError):
    """A proxy is set up and cannot be used now. A transport error, so readers treat it like any failed request."""


def configured() -> bool:
    return bool((os.getenv("LEADX_DIRECTORY_PROXY") or "").strip() or geonix_client.configured())


def _is_direct(host: str) -> bool:
    if not host or "." not in host or host.endswith((".local", ".internal", ".localhost")) or host in _DIRECT:
        return True
    if any((urlsplit(os.getenv(name) or "").hostname or "") == host for name in _OWN_SERVICES):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def used_today() -> int:
    """Bytes read through the proxy by this process today."""
    if _used["day"] != date.today():
        _used.update(day=date.today(), bytes=0)
    return _used["bytes"]


def count(amount: int) -> None:
    used_today()
    _used["bytes"] += amount


def _alert(subject: str, body: str) -> None:
    """One message for each subject every few hours, from a coroutine or from a thread."""
    if time.monotonic() - _alerted.get(subject, -_ALERT_EVERY) < _ALERT_EVERY:
        return
    _alerted[subject] = time.monotonic()
    from app.integrations.prod.alerts import notify  # shortcut: each process alerts on its own
    try:
        task = asyncio.get_running_loop().create_task(notify(subject, body))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except RuntimeError:  # called in a worker thread
        try:
            asyncio.run(notify(subject, body))
        except Exception as exc:
            logger.warning("proxy alert not sent: %s", type(exc).__name__)


def _fail(why: str) -> None:
    global _down_until
    _down_until = time.monotonic() + _PAUSE_SECONDS
    logger.error("proxy unusable, lead reads are paused: %s", why)
    _alert("Acelune: proxy unusable", f"Lead reads are paused: {why}. Nothing is read from the server's own address.")
    raise ProxyDown(why)


def proxy_for(url: str, session: Optional[str] = None) -> Optional[str]:
    """None: go direct. Otherwise the proxy for this website. May look the gateway up: call in a thread from async code."""
    host = (urlsplit(url).hostname or "").lower()
    if not configured() or _is_direct(host):
        return None
    if time.monotonic() < _down_until:
        raise ProxyDown("paused after a proxy failure")
    cap = int(os.getenv("LEADX_PROXY_MB_PER_DAY") or 0)
    # shortcut: the cap counts this process only; the provider's own remaining traffic is the shared stop
    if cap > 0 and used_today() >= cap * 1_000_000:
        _fail("today's proxy traffic cap is used up")
    manual = (os.getenv("LEADX_DIRECTORY_PROXY") or "").strip()
    base = manual or geonix_client.gateway_url()
    if not base:
        _fail("the proxy gateway is not available")
    if not manual:
        left = geonix_client.traffic_left()
        if left == 0:
            _fail("the proxy traffic is used up")
        if left is not None and left < _LOW_BYTES:
            _alert("Acelune: proxy traffic low", f"About {left // 1_000_000} MB of proxy traffic is left.")
    session = session or hashlib.sha1(f"{_salt}:{host}:{_refusals.get(host, 0)}".encode()).hexdigest()[:16]
    return geonix_client.with_session(base, session)


def browser_proxy(url: str) -> Optional[dict]:
    """The same route in the shape a browser wants it."""
    proxy = proxy_for(url)
    if not proxy:
        return None
    parts = urlsplit(proxy)
    out = {"server": f"{parts.scheme}://{parts.hostname}:{parts.port}"}
    if parts.username:
        out.update(username=unquote(parts.username), password=unquote(parts.password or ""))
    return out


def route_instaloader(loader):
    """Instaloader uses its own requests sessions, and copies them without their proxy."""
    proxy = proxy_for("https://www.instagram.com")
    if not proxy:
        return loader
    from instaloader import instaloadercontext as context
    if not getattr(context.copy_session, "routed", False):
        original = context.copy_session

        def copy_session(session, *args, **kwargs):
            new = original(session, *args, **kwargs)
            new.proxies, new.trust_env = dict(session.proxies), session.trust_env
            return new

        copy_session.routed = True
        context.copy_session = copy_session
    session = loader.context._session
    session.proxies, session.trust_env = {"http": proxy, "https": proxy}, False
    return loader


def refused(url: str) -> None:
    """The site turned us away: its next visit gets another address."""
    host = (urlsplit(url).hostname or "").lower()
    _refusals[host] = _refusals.get(host, 0) + 1


def ready() -> bool:
    """False while a proxy is set up and unusable: queued work should wait, not run and find nothing."""
    try:
        proxy_for("https://ready-check.example.com")
        return True
    except ProxyDown:
        return False


def status() -> dict:
    """For the admin route check. Blocking: call in a thread."""
    if not configured():
        return {"configured": False}
    left, ok = None, ready()
    if ok:
        left = geonix_client.traffic_left()
    return {"configured": True, "ready": ok, "traffic_left_mb": None if left is None else left // 1_000_000}


class _Counted(httpx.AsyncByteStream):
    def __init__(self, inner): self.inner = inner

    async def __aiter__(self):
        async for chunk in self.inner:
            count(len(chunk))
            yield chunk

    async def aclose(self): await self.inner.aclose()


class _Routed(httpx.AsyncBaseTransport):
    """Chooses the route for each request, redirects included."""

    def __init__(self, options: dict):
        self.options, self.pools = options, {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        proxy = await asyncio.to_thread(proxy_for, url)
        pool = self.pools.pop(proxy, None)
        if pool is None:
            pool = httpx.AsyncHTTPTransport(proxy=proxy, **{"verify": _ssl(), **self.options})
        self.pools[proxy] = pool  # most recently used last
        if len(self.pools) > _MAX_POOLS:  # shortcut: the oldest pool is closed even if a slow read is still on it
            await self.pools.pop(next(iter(self.pools))).aclose()
        try:
            response = await pool.handle_async_request(request)
        except httpx.ProxyError as exc:
            if "407" in str(exc) or "402" in str(exc):
                _fail("the proxy refused our login or has no traffic left")
            raise
        if proxy:
            if response.status_code == 407:
                await response.aclose()
                _fail("the proxy refused our login or has no traffic left")
            if response.status_code in _REFUSED:
                refused(url)
            response.stream = _Counted(response.stream)
        return response

    async def aclose(self) -> None:
        for pool in self.pools.values():
            await pool.aclose()


def _ssl():
    global _ssl_context
    if _ssl_context is None:
        _ssl_context = httpx.create_ssl_context()
    return _ssl_context


def client(**kwargs) -> httpx.AsyncClient:
    """``httpx.AsyncClient`` for reading other people's sites. Without a proxy set up it is exactly that."""
    if not configured():
        return httpx.AsyncClient(**kwargs)
    options = {k: kwargs.pop(k) for k in ("verify", "cert", "http1", "http2", "limits") if k in kwargs}
    kwargs.pop("trust_env", None)
    return httpx.AsyncClient(transport=_Routed(options), trust_env=False, **kwargs)


async def _pipe(reader, writer, counted: bool) -> None:
    try:
        while chunk := await reader.read(65536):
            if counted:
                count(len(chunk))
            writer.write(chunk)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


async def _forward(reader, writer) -> None:
    """One connection from the search server or the LinkedIn browser, sent on by the same rule."""
    from app.integrations.prod.net_safety import assert_public_url
    up = None
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        line, rest = head.split(b"\r\n", 1)
        method, target, version = line.decode("latin-1").split(" ", 2)
        tunnel = method == "CONNECT"
        url = f"https://{target}" if tunnel else target
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not host or await assert_public_url(url):
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        # A new address for every connection, except LinkedIn: a logged-in cookie that keeps moving gets challenged.
        session = None if host.endswith("linkedin.com") else secrets.token_hex(8)
        proxy = await asyncio.to_thread(proxy_for, url, session)
        if proxy:
            via = urlsplit(proxy)
            up_reader, up = await asyncio.open_connection(via.hostname, via.port)
            login = base64.b64encode(f"{unquote(via.username or '')}:{unquote(via.password or '')}".encode())
            up.write(line + b"\r\nProxy-Authorization: Basic " + login + b"\r\n" + rest)
        else:
            up_reader, up = await asyncio.open_connection(host, parts.port or (443 if tunnel else 80))
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                up.write(f"{method} {path} {version}\r\n".encode("latin-1") + rest)
        if proxy:
            status = await asyncio.wait_for(up_reader.readline(), 30)
            if b" 407" in status or b" 402" in status:
                _fail("the proxy refused our login or has no traffic left")
            writer.write(status)
        await asyncio.gather(_pipe(reader, up, bool(proxy)), _pipe(up_reader, writer, bool(proxy)))
    except (ProxyDown, OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError,
            asyncio.LimitOverrunError) as exc:
        logger.debug("forward failed: %s", type(exc).__name__)
        try:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        except OSError:
            pass
    finally:
        if up:
            up.close()
        writer.close()


async def serve_forwarder(port: int, host: str = "0.0.0.0"):
    """A plain HTTP proxy for our own containers only: the port is never published."""
    return await asyncio.start_server(_forward, host, port)
