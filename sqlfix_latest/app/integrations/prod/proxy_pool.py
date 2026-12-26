"""Rotating pool of high-score proxies for discovery and enrichment.

Auto-starts via proxy_autostart. Only proxies with score >= PROXY_POOL_MIN_SCORE
(default 70) are accepted. Empty or unreachable pool falls back to direct.
Internal hosts and paid/API endpoints are never proxied.

The first request that needs a proxy waits for a short, bounded load so a pool
that is already populated is used immediately. Later refreshes stay non-blocking.
Authenticated proxy URLs (user:pass@host) are accepted; credentials are masked
in logs and error text.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote, urlparse

logger = logging.getLogger("lead_engine.proxy_pool")

_BLOCK_STATUS = {401, 403, 429, 451}
_API_HOST_SUFFIXES = (
    "supabase.co", "supabase.in", "stripe.com", "razorpay.com", "nowpayments.io",
    "serper.dev", "googleapis.com", "openai.com", "anthropic.com", "groq.com",
    "openrouter.ai", "hunter.io", "apollo.io", "peopledatalabs.com",
    "abuseipdb.com", "ipqualityscore.com", "geonix.com",
)
_USERINFO_RE = re.compile(r"((?:https?|socks4|socks5)://)([^/\s]+)@", re.I)
_SESSION_RE = re.compile(r"\{session\}", re.I)
_CF_HTML = re.compile(
    r"attention required|just a moment|challenges\.cloudflare\.com|cf-browser-verification|cf-chl-|challenge-platform",
    re.I,
)
_CF_TITLE = re.compile(
    r"<title>\s*(just a moment\.\.\.|attention required! \| cloudflare)\s*</title>",
    re.I,
)
_CF_INTERSTITIAL = re.compile(
    r"/cdn-cgi/challenge-platform/|cf-browser-verification|cf-chl-|challenges\.cloudflare\.com",
    re.I,
)
_WAF_SHORT_PAGE = 20000
_TLS_ERR = re.compile(r"certificate|ssl|tls", re.I)
_pool: list[str] = []
_cooldown: dict[str, float] = {}
_domain_cooldown: dict[str, float] = {}
_index = 0
_loaded_at = 0.0
_refresh_task: Optional[asyncio.Task] = None
_load_lock = threading.Lock()


def reset_state() -> None:
    global _pool, _cooldown, _domain_cooldown, _index, _loaded_at, _refresh_task
    _pool, _cooldown, _domain_cooldown, _index, _loaded_at = [], {}, {}, 0, 0.0
    _refresh_task = None
    try:
        from app.integrations.prod.geonix_client import reset_state as reset_geonix
        reset_geonix()
    except Exception as exc:
        logger.debug("geonix cache reset skipped: %s", type(exc).__name__)


def _ttl() -> float:
    try:
        return max(5.0, float(os.getenv("PROXY_POOL_TTL", "300")))
    except ValueError:
        return 300.0


def _cooldown_s() -> float:
    try:
        return max(1.0, float(os.getenv("PROXY_POOL_COOLDOWN", "120")))
    except ValueError:
        return 120.0


def _min_score() -> int:
    try:
        return int(os.getenv("PROXY_POOL_MIN_SCORE", "70"))
    except ValueError:
        return 70


def _initial_timeout() -> float:
    try:
        return min(10.0, max(0.5, float(os.getenv("PROXY_POOL_LOAD_TIMEOUT", "3"))))
    except ValueError:
        return 3.0


def pool_url() -> str:
    return (os.getenv("PROXY_POOL_URL") or "").strip()


def pool_file() -> str:
    return (os.getenv("PROXY_POOL_FILE") or "").strip()


def isp_list_url() -> str:
    return (os.getenv("ISP_PROXY_LIST_URL") or "").strip()


def isp_list_auth_header() -> str:
    return (os.getenv("ISP_PROXY_LIST_AUTH_HEADER") or "").strip()


def residential_gateway() -> str:
    manual = (os.getenv("RESIDENTIAL_PROXY_URL") or os.getenv("LEADX_RESIDENTIAL_PROXY_URL") or "").strip()
    if manual:
        return manual
    try:
        from app.integrations.prod.geonix_client import configured as geonix_configured, gateway_template
        if geonix_configured():
            return gateway_template()
    except Exception as exc:
        logger.info("geonix gateway unavailable: %s", type(exc).__name__)
    return ""


def directory_proxy() -> str:
    return (os.getenv("LEADX_DIRECTORY_PROXY") or "").strip()


def explicit_egress() -> str:
    """Residential gateway or single directory proxy. Preferred over the free pool."""
    return residential_gateway() or directory_proxy()


def residential_configured() -> bool:
    return bool(explicit_egress() or pool_file() or isp_list_url())


_DEFAULT_FORCE_DOMAINS = ("yellowpages.com", "superpages.com", "dexknows.com")
_ESCALATE_STATUS = {403, 429, 503}


def bandwidth_saver_enabled() -> bool:
    """Direct-first fetches that spend residential bandwidth only when needed. Default on."""
    return os.getenv("LEADX_PROXY_BANDWIDTH_SAVER", "1").lower() not in ("0", "false", "no")


def force_proxy_domains() -> set[str]:
    raw = os.getenv("LEADX_PROXY_FORCE_DOMAINS")
    if raw is None or not str(raw).strip():
        return set(_DEFAULT_FORCE_DOMAINS)
    return {part.strip().lower().removeprefix("www.") for part in raw.split(",") if part.strip()}


def force_proxy_domain(url: str) -> bool:
    try:
        host = (urlparse((url or "").strip()).hostname or "").lower().removeprefix("www.")
    except Exception:
        return False
    return bool(host) and any(host == d or host.endswith("." + d) for d in force_proxy_domains())


def use_proxy_first(url: str) -> bool:
    """Proxy immediately for force domains, or for every URL when bandwidth saver is off."""
    if not bandwidth_saver_enabled():
        return True
    return force_proxy_domain(url)


def should_escalate_to_proxy(status: Optional[int] = None, headers: Optional[dict] = None,
                             html: str = "", error: str = "") -> bool:
    if isinstance(status, int) and status in _ESCALATE_STATUS:
        return True
    return is_waf_block(status, headers, html, error)


def proxy_max_bytes() -> int:
    try:
        return max(64_000, int(os.getenv("LEADX_PROXY_MAX_BYTES", "2000000")))
    except ValueError:
        return 2_000_000


def configured() -> bool:
    return bool(residential_configured() or pool_url())


def _offline_run() -> bool:
    if os.getenv("LEADX_PROXY_ROTATION_IN_TESTS", "").lower() in ("1", "true", "yes"):
        return False
    if os.getenv("LOCAL_VALIDATION_MODE", "").lower() in ("1", "true", "yes"):
        return True
    return bool(os.getenv("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def active() -> bool:
    if residential_configured():
        return not _offline_run() and os.getenv("LEADX_PROXY_ROTATION", "1") != "0"
    if not _offline_run() and os.getenv("LEADX_PROXY_AUTOSTART", "1") != "0":
        try:
            from app.integrations.prod.proxy_autostart import ensure_started
            ensure_started()
        except Exception as exc:
            logger.info("proxy autostart skipped: %s", type(exc).__name__)
    return configured() and not _offline_run() and os.getenv("LEADX_PROXY_ROTATION", "1") != "0"


def _host_is_internal(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    if not h or h == "localhost" or h.endswith((".local", ".internal", ".localhost", ".lan")):
        return True
    if "." not in h and ":" not in h:
        return True
    try:
        import ipaddress
        addr = ipaddress.ip_address(h.split("%", 1)[0])
        return not addr.is_global
    except ValueError:
        return False


def should_proxy_url(url: str) -> bool:
    if not active():
        return False
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if _host_is_internal(host):
        return False
    if any(host == s or host.endswith("." + s) for s in _API_HOST_SUFFIXES):
        return False
    pool_host = urlparse(pool_url()).hostname if pool_url() else None
    if pool_host and host == pool_host.lower():
        return False
    egress = explicit_egress()
    egress_host = urlparse(egress if "://" in egress else "http://" + egress).hostname if egress else None
    if egress_host and host == egress_host.lower():
        return False
    if domain_cooling(host) and not session_rotating():
        return False
    return True


def _socks_ok() -> bool:
    try:
        import socksio  # noqa: F401
        return True
    except ImportError:
        return False


def redact_proxy(addr: Optional[str]) -> str:
    """Return a proxy URL with userinfo replaced by ***:***."""
    raw = (addr or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else "http://" + raw)
        if parsed.username is None and parsed.password is None:
            return raw
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port else ""
        scheme = parsed.scheme or "http"
        return f"{scheme}://***:***@{host}{port}"
    except Exception:
        return redact_text(raw)


def redact_text(text: str) -> str:
    """Mask user:pass@ credentials and Geonix API keys in log/error text."""
    if not text:
        return ""
    masked = _USERINFO_RE.sub(r"\1***:***@", text)
    try:
        from app.integrations.prod.geonix_client import redact_text as redact_geonix
        return redact_geonix(masked)
    except Exception:
        return masked


def _format_proxy(parsed) -> str:
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    auth = ""
    if parsed.username is not None:
        user = quote(unquote(parsed.username), safe="")
        if parsed.password is not None:
            auth = f"{user}:{quote(unquote(parsed.password), safe='')}@"
        else:
            auth = f"{user}@"
    return f"{parsed.scheme}://{auth}{host}:{parsed.port}"


def _accept(addr: str, score: Optional[int] = None) -> Optional[str]:
    raw = (addr or "").strip()
    if not raw or raw.startswith("#"):
        return None
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https", "socks4", "socks5") or not parsed.hostname or not parsed.port:
        return None
    if parsed.scheme.startswith("socks") and not _socks_ok():
        return None
    if score is not None and score < _min_score():
        return None
    return _format_proxy(parsed)


def normalize_proxy_url(addr: str) -> Optional[str]:
    """Accept a paid/residential proxy URL, including user:pass@host forms."""
    return _accept(addr, score=None)


def new_session_id() -> str:
    return secrets.token_hex(8)


def session_rotating() -> bool:
    raw = f"{residential_gateway()} {directory_proxy()}".lower()
    return "{session}" in raw


def materialize_proxy(template: str, session: Optional[str] = None) -> Optional[str]:
    """Expand ``{session}`` in a gateway URL and return a usable proxy URL."""
    raw = (template or "").strip()
    if not raw:
        return None
    if _SESSION_RE.search(raw):
        raw = _SESSION_RE.sub(session or new_session_id(), raw)
    return normalize_proxy_url(raw)


def parse_proxy_line(line: str) -> Optional[str]:
    """Parse host:port, host:port:user:pass, or a full proxy URL."""
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    if "://" in raw:
        return normalize_proxy_url(raw)
    parts = raw.split(":")
    if len(parts) == 2 and parts[1].isdigit():
        return normalize_proxy_url(f"http://{parts[0]}:{parts[1]}")
    if len(parts) >= 4 and parts[1].isdigit():
        host, port, user = parts[0], parts[1], parts[2]
        password = ":".join(parts[3:])
        return normalize_proxy_url(f"http://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}")
    return normalize_proxy_url(raw)


def parse_isp_payload(payload) -> list[str]:
    """Parse plain text, JSON lines, or Webshare-style {results:[...]} payloads."""
    rows: list = []
    if isinstance(payload, dict):
        rows = payload.get("results") or payload.get("proxies") or payload.get("data") or []
    elif isinstance(payload, list):
        rows = payload
    elif isinstance(payload, str):
        text = payload.strip()
        if not text:
            return []
        if text[0] in "[{":
            try:
                return parse_isp_payload(json.loads(text))
            except json.JSONDecodeError:
                rows = text.splitlines()
        else:
            rows = text.splitlines()
    out: list[str] = []
    seen: set[str] = set()
    for row in rows:
        accepted = None
        if isinstance(row, str):
            accepted = parse_proxy_line(row)
        elif isinstance(row, dict):
            addr = str(row.get("addr") or row.get("proxy") or "")
            if not addr:
                host = str(row.get("proxy_address") or row.get("host") or row.get("ip") or "")
                port = row.get("port")
                user = row.get("username") or row.get("user")
                password = row.get("password") or row.get("pass")
                scheme = str(row.get("scheme") or row.get("protocol") or "http")
                if host and port:
                    if user:
                        addr = f"{scheme}://{quote(str(user), safe='')}:{quote(str(password or ''), safe='')}@{host}:{port}"
                    else:
                        addr = f"{scheme}://{host}:{port}"
            accepted = parse_proxy_line(addr) if addr else None
        if accepted and accepted not in seen:
            seen.add(accepted)
            out.append(accepted)
    return out


def _auth_headers() -> dict[str, str]:
    raw = isp_list_auth_header()
    if not raw:
        return {}
    if ":" in raw:
        name, value = raw.split(":", 1)
        return {name.strip(): value.strip()}
    return {"Authorization": raw}


def _fetch_isp_list(url: str, timeout: float = 5.0) -> list[str]:
    import httpx
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        response = client.get(url, headers=_auth_headers())
        response.raise_for_status()
        ctype = (response.headers.get("content-type") or "").lower()
        if "json" in ctype or (response.text or "").lstrip()[:1] in "[{":
            try:
                return parse_isp_payload(response.json())
            except Exception:
                return parse_isp_payload(response.text)
        return parse_isp_payload(response.text)


def explicit_proxy_for_url(url: str = "") -> Optional[str]:
    """Return a fresh residential gateway proxy, else a single directory proxy."""
    raw = residential_gateway() or directory_proxy()
    if not raw:
        return None
    if url:
        try:
            parsed = urlparse((url or "").strip())
        except Exception:
            return None
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host or _host_is_internal(host):
            return None
        if any(host == s or host.endswith("." + s) for s in _API_HOST_SUFFIXES):
            return None
    return materialize_proxy(raw)


def _rows_from_payload(payload) -> list[str]:
    rows = payload.get("proxies") if isinstance(payload, dict) else payload
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(rows, list):
        return out
    for row in rows:
        if isinstance(row, str):
            addr, score, status = row, None, "clean"
        elif isinstance(row, dict):
            addr = str(row.get("addr") or "")
            score = row.get("score")
            status = str(row.get("status") or "clean")
            try:
                score = int(score) if score is not None else None
            except (TypeError, ValueError):
                score = None
        else:
            continue
        if status and status != "clean":
            continue
        accepted = _accept(addr, score)
        if accepted and accepted not in seen:
            seen.add(accepted)
            out.append(accepted)
    return out


def _load_file(path: str) -> list[str]:
    text = Path(path).read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []
    if path.endswith(".jsonl") or (stripped[0] == "{" and "\n" in stripped):
        rows = []
        for line in stripped.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append(line)
        return _rows_from_payload(rows)
    if stripped[0] in "[{":
        return _rows_from_payload(json.loads(stripped))
    return _rows_from_payload(stripped.splitlines())


def _fetch_url(url: str, timeout: float = 5.0) -> list[str]:
    import httpx
    sep = "&" if "?" in url else "?"
    target = url if "min_score=" in url else f"{url}{sep}min_score={_min_score()}&limit=200"
    if "ip_type=" not in target:
        target += "&ip_type=residential,isp,mobile"
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        r = client.get(target)
        r.raise_for_status()
        return _rows_from_payload(r.json())


def load_now(timeout: Optional[float] = None) -> list[str]:
    global _pool, _loaded_at
    try:
        if pool_file():
            loaded = _load_file(pool_file())
        elif isp_list_url():
            loaded = _fetch_isp_list(isp_list_url(), timeout=5.0 if timeout is None else timeout)
        elif residential_gateway() or directory_proxy():
            loaded = []
        elif pool_url():
            loaded = _fetch_url(pool_url(), timeout=5.0 if timeout is None else timeout)
        else:
            loaded = []
        _pool = loaded
        _loaded_at = time.time()
        return list(_pool)
    except Exception as exc:
        logger.info("proxy pool refresh skipped: %s", type(exc).__name__)
        _loaded_at = time.time()
        return list(_pool)


async def refresh() -> list[str]:
    return await asyncio.to_thread(load_now)


def _needs_initial_load() -> bool:
    return _loaded_at == 0.0 and not _pool


def _load_initial() -> None:
    """Bounded synchronous load used only when the in-memory cache is still empty."""
    with _load_lock:
        if not _needs_initial_load():
            return
        load_now(timeout=_initial_timeout())


def _schedule_refresh() -> None:
    global _refresh_task
    if time.time() - _loaded_at < _ttl() and (_pool or _loaded_at):
        return
    if pool_file() or isp_list_url():
        load_now()
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _refresh_task is not None and not _refresh_task.done():
        return
    _refresh_task = loop.create_task(refresh())


def _ensure_pool() -> None:
    if _needs_initial_load():
        _load_initial()
        return
    _schedule_refresh()


def _healthy() -> list[str]:
    now = time.time()
    return [p for p in _pool if _cooldown.get(p, 0) <= now]


def next_proxy(url: str = "") -> Optional[str]:
    global _index
    host = ""
    if url:
        try:
            host = urlparse(url).hostname or ""
        except Exception:
            return None
        if host and domain_cooling(host) and not session_rotating():
            return None
        explicit = explicit_proxy_for_url(url)
        if explicit:
            return explicit
        if not should_proxy_url(url):
            return None
    elif explicit_egress():
        return materialize_proxy(explicit_egress())
    elif not active():
        return None
    if residential_configured() and not pool_file() and not isp_list_url() and not explicit_egress():
        return None
    if not pool_file() and not isp_list_url() and not pool_url():
        return None
    if url and not should_proxy_url(url):
        return None
    _ensure_pool()
    healthy = _healthy()
    if not healthy:
        return None
    proxy = healthy[_index % len(healthy)]
    _index += 1
    return proxy


def proxy_for_url(url: str) -> Optional[str]:
    return next_proxy(url)


def mark_unhealthy(proxy: Optional[str], reason: str = "") -> None:
    if not proxy:
        return
    _cooldown[proxy] = time.time() + _cooldown_s()
    if reason:
        logger.info("proxy cooled down (%s)", redact_text(reason)[:80])


def domain_cooling(host_or_url: str) -> bool:
    host = (host_or_url or "").lower()
    if "://" in host:
        host = (urlparse(host).hostname or "").lower()
    host = host.removeprefix("www.")
    return bool(host) and _domain_cooldown.get(host, 0) > time.time()


def mark_domain_cooldown(host_or_url: str, reason: str = "") -> None:
    host = (host_or_url or "").lower()
    if "://" in host:
        host = (urlparse(host).hostname or "").lower()
    host = host.removeprefix("www.")
    if not host:
        return
    _domain_cooldown[host] = time.time() + _cooldown_s()
    if reason:
        logger.info("domain cooled down (%s)", redact_text(reason)[:80])


def is_block_status(status: Optional[int]) -> bool:
    return isinstance(status, int) and status in _BLOCK_STATUS


def _cf_interstitial(html: str) -> bool:
    body = html or ""
    if _CF_TITLE.search(body):
        return True
    if len(body) >= _WAF_SHORT_PAGE:
        return False
    return bool(_CF_INTERSTITIAL.search(body) or _CF_HTML.search(body))


def is_waf_block(status: Optional[int] = None, headers: Optional[dict] = None, html: str = "", error: str = "") -> bool:
    hdrs = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    if hdrs.get("cf-mitigated"):
        return True
    if error and _TLS_ERR.search(error):
        return True
    body = html or ""
    if status == 200:
        return _cf_interstitial(body)
    if _CF_HTML.search(body) or _CF_INTERSTITIAL.search(body) or _CF_TITLE.search(body):
        return True
    if isinstance(status, int) and status in (403, 503) and "cloudflare" in hdrs.get("server", ""):
        return True
    return False
