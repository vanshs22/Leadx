"""Free business-directory discovery with always-on good-proxy preference.

On discover_directories the system waits briefly for the proxy pool (score >= 70)
then uses clean proxies for fetches. If none are ready, it falls back to direct.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Optional
from urllib import robotparser
from urllib.parse import quote_plus, urlsplit

from app.integrations.prod.directory_extract import parse_detail_page, parse_directory_page
from app.integrations.prod.industry_terms import canonical
from app.integrations.prod.web_search import norm_url, web_search

logger = logging.getLogger("lead_engine.directory_discovery")

DEFAULT_DOMAINS = (
    "yellowpages.com", "superpages.com", "bbb.org", "hotfrog.com", "manta.com", "chamberofcommerce.com",
    "cylex.us.com", "brownbook.net", "merchantcircle.com", "yell.com", "yellowpages.ca", "yellowpages.com.au",
    "justdial.com", "sulekha.com", "192.com", "europages.com", "dexknows.com",
)
DOMAIN_COUNTRY = {"yellowpages.com": "US", "superpages.com": "US", "bbb.org": "US", "manta.com": "US", "chamberofcommerce.com": "US",
                  "cylex.us.com": "US", "merchantcircle.com": "US", "dexknows.com": "US", "yell.com": "GB", "192.com": "GB", "yellowpages.ca": "CA",
                  "yellowpages.com.au": "AU", "justdial.com": "IN", "sulekha.com": "IN", "europages.com": None, "hotfrog.com": None, "brownbook.net": None}
_US_STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())
_COUNTRY_WORDS = {"IN": ("india",), "GB": ("united kingdom", "england", "scotland", "wales", " uk"), "CA": ("canada",), "AU": ("australia",),
                  "US": ("usa", "united states", "u.s.")}
DEFAULT_BLOCKED = {"bbb.org", "manta.com", "brownbook.net", "chamberofcommerce.com", "cylex.us.com", "yelp.com"}
_BLOCK_STATUS = {401, 403, 429, 451, 503}
_INTERVAL = {"yellowpages.com": 6.0}
_CAPTCHA = re.compile(r"(captcha|are you a (human|robot)|unusual traffic|access denied|verify you are human)", re.I)
_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
_US_LOC = re.compile(r"^\s*([A-Za-z.\- ]+?)\s*,\s*([A-Za-z]{2})\b")

_last_hit: dict[str, float] = {}
_locks: dict[str, asyncio.Lock] = {}
_blocked: dict[str, int] = {}
_logged_skip: set[str] = set()
_robots: dict[str, Optional[robotparser.RobotFileParser]] = {}


def _policy(domain: str) -> dict:
    try:
        return (json.loads(os.getenv("LEADX_DIRECTORY_POLICY") or "{}") or {}).get(domain, {}) or {}
    except Exception:
        return {}


def _domain(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def _registrable(domain: str) -> str:
    for d in DEFAULT_DOMAINS:
        if domain == d or domain.endswith("." + d):
            return d
    return domain


def reset_state() -> None:
    _last_hit.clear(); _blocked.clear(); _robots.clear()


def domain_enabled(domain: str) -> bool:
    return os.getenv("LEADX_DIRECTORY_SCRAPING", "1") != "0" and _policy(domain).get("enabled", domain not in DEFAULT_BLOCKED) \
        and _blocked.get(domain, 0) < int(os.getenv("LEADX_DIRECTORY_BREAKER", "3"))


def _fetch_offline() -> bool:
    try:
        from app.integrations.prod.proxy_pool import _offline_run
        return _offline_run()
    except Exception:
        return bool(os.getenv("PYTEST_CURRENT_TEST"))


def _egress_proxy(url: str) -> Optional[str]:
    try:
        from app.integrations.prod.proxy_pool import (
            explicit_proxy_for_url, proxy_for_url, use_proxy_first,
        )
        if not use_proxy_first(url):
            return None
        return explicit_proxy_for_url(url) or proxy_for_url(url)
    except Exception:
        proxy = (os.getenv("LEADX_DIRECTORY_PROXY") or "").strip()
        return proxy or None


def _any_proxy(url: str) -> Optional[str]:
    try:
        from app.integrations.prod.proxy_pool import explicit_proxy_for_url, proxy_for_url
        return explicit_proxy_for_url(url) or proxy_for_url(url)
    except Exception:
        proxy = (os.getenv("LEADX_DIRECTORY_PROXY") or "").strip()
        return proxy or None


async def _robots_ok(url: str, domain: str) -> bool:
    mode = _policy(domain).get("robots") or os.getenv("LEADX_DIRECTORY_ROBOTS", "respect")
    if mode == "ignore":
        return True
    sp = urlsplit(url)
    host = sp.netloc.lower()
    if host not in _robots:
        rp = robotparser.RobotFileParser()
        robots_url = f"{sp.scheme}://{host}/robots.txt"
        try:
            from app.integrations.prod.browser_fetch import fetch as browser_fetch
            from app.integrations.prod.proxy_pool import is_waf_block, should_escalate_to_proxy
            res = None
            for _ in range(3):
                proxy = _egress_proxy(robots_url)
                candidate = await browser_fetch(robots_url, proxy=proxy, timeout=10, follow_redirects=True)
                status = candidate.get("status")
                html = candidate.get("html") or ""
                if status == 200:
                    res = candidate
                    break
                if proxy is None and should_escalate_to_proxy(status, candidate.get("headers"), html, candidate.get("error") or ""):
                    proxy = _any_proxy(robots_url)
                    if proxy:
                        candidate = await browser_fetch(robots_url, proxy=proxy, timeout=10, follow_redirects=True)
                        status = candidate.get("status")
                        html = candidate.get("html") or ""
                        if status == 200:
                            res = candidate
                            break
                if is_waf_block(status, candidate.get("headers"), html, candidate.get("error") or ""):
                    continue
                res = candidate
                break
            status = (res or {}).get("status")
            html = (res or {}).get("html") or ""
            if status in (401, 403) and not is_waf_block(status, (res or {}).get("headers"), html, (res or {}).get("error") or ""):
                rp.disallow_all = True
            elif status == 200:
                rp.parse(html.splitlines())
            elif status is None or (isinstance(status, int) and status >= 400):
                rp.allow_all = True
            else:
                rp.parse(html.splitlines())
        except Exception:
            rp.allow_all = True
        _robots[host] = rp
    return _robots[host].can_fetch(_UA, url)


async def _proxy_fetch(url: str, proxy: str) -> dict:
    from app.integrations.prod.browser_fetch import fetch as browser_fetch
    from app.integrations.prod.net_safety import assert_public_url
    if await assert_public_url(url):
        return {"ok": False}
    try:
        res = await browser_fetch(url, proxy=proxy, timeout=25, follow_redirects=False)
        return {
            "ok": bool(res.get("ok")),
            "html": res.get("html") or "",
            "status": res.get("status"),
            "headers": res.get("headers") or {},
            "error": res.get("error"),
        }
    except Exception as e:
        err = str(e)
        try:
            from app.integrations.prod.proxy_pool import redact_text
            err = redact_text(err)
        except Exception:
            err = "proxy fetch failed"
        return {"ok": False, "error": err[:100]}


async def fetch_page(url: str) -> Optional[str]:
    domain = _registrable(_domain(url))
    if not domain_enabled(domain):
        if domain in DEFAULT_BLOCKED and domain not in _logged_skip:
            _logged_skip.add(domain)
            logger.info("directory %s skipped: refuses automated clients (enable via LEADX_DIRECTORY_POLICY)", domain)
        return None
    if not await _robots_ok(url, domain):
        logger.info("directory %s: robots.txt disallows %s", domain, urlsplit(url).path)
        return None
    lock = _locks.setdefault(domain, asyncio.Lock())
    async with lock:
        wait = float(_policy(domain).get("min_interval", os.getenv("LEADX_DIRECTORY_MIN_INTERVAL") or _INTERVAL.get(domain, 1.5)))
        delay = _last_hit.get(domain, 0) + wait - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        res = None
        waf_seen = False
        try:
            from app.integrations.prod.proxy_pool import (
                explicit_proxy_for_url, is_block_status, is_waf_block, mark_domain_cooldown,
                mark_unhealthy, proxy_for_url, should_escalate_to_proxy, use_proxy_first,
            )
            tried: set[str] = set()
            session_rotating = "{session}" in (
                (os.getenv("RESIDENTIAL_PROXY_URL") or "")
                + (os.getenv("LEADX_RESIDENTIAL_PROXY_URL") or "")
                + (os.getenv("LEADX_DIRECTORY_PROXY") or "")
            ).lower()

            async def _try_proxies() -> Optional[dict]:
                nonlocal waf_seen
                found = None
                for _ in range(3):
                    pool_proxy = explicit_proxy_for_url(url) or proxy_for_url(url)
                    if not pool_proxy:
                        break
                    if pool_proxy in tried and not session_rotating:
                        break
                    tried.add(pool_proxy)
                    candidate = await _proxy_fetch(url, pool_proxy)
                    status = candidate.get("status")
                    html = candidate.get("html") or ""
                    waf = is_waf_block(status, candidate.get("headers"), html, candidate.get("error") or "")
                    if candidate.get("ok") and not is_block_status(status) and not waf:
                        return candidate
                    if candidate.get("error") or status is None or is_block_status(status) or waf:
                        mark_unhealthy(pool_proxy, candidate.get("error") or f"http_{status}")
                        waf_seen = waf_seen or waf
                        continue
                    found = candidate
                    break
                if found is None and waf_seen and not session_rotating:
                    mark_domain_cooldown(url, "waf")
                return found

            proxy_first = use_proxy_first(url)
            if proxy_first:
                res = await _try_proxies()
            elif not _fetch_offline():
                from app.integrations.prod.browser_fetch import fetch as browser_fetch
                direct = await browser_fetch(url, timeout=25, follow_redirects=False)
                status = direct.get("status")
                html = direct.get("html") or ""
                waf = is_waf_block(status, direct.get("headers"), html, direct.get("error") or "")
                if direct.get("ok") and not is_block_status(status) and not waf:
                    res = direct
                elif should_escalate_to_proxy(status, direct.get("headers"), html, direct.get("error") or ""):
                    res = await _try_proxies()
                    if res is None:
                        res = direct if direct.get("html") else None
                else:
                    res = direct if direct.get("html") or direct.get("ok") else None
        except Exception as exc:
            logger.info("directory proxy pool skipped: %s", type(exc).__name__)
            res = None
        if res is None:
            if not _fetch_offline():
                from app.integrations.prod.browser_fetch import fetch as browser_fetch
                direct = await browser_fetch(url, timeout=25, follow_redirects=False)
                if direct.get("ok"):
                    res = direct
            if res is None:
                from app.integrations.prod.enricher import fetch_scrapling
                res = await fetch_scrapling(url)
        _last_hit[domain] = time.monotonic()
    html = res.get("html") or ""
    status = res.get("status")
    blocked = (isinstance(status, int) and status in _BLOCK_STATUS) or (len(html) < 20000 and _CAPTCHA.search(html))
    if blocked or (not res.get("ok") and not html):
        _blocked[domain] = _blocked.get(domain, 0) + int(bool(blocked))
        if blocked:
            logger.warning("directory %s blocked us (status=%s); breaker %s", domain, status, _blocked[domain])
        return None
    _blocked[domain] = 0
    return html


_CATEGORY = {"dentist": "dentists", "lawyer": "attorneys", "roofer": "roofing-contractors", "plumber": "plumbers",
             "hvac": "air-conditioning-service-repair", "real estate": "real-estate-agents", "real estate agent": "real-estate-agents",
             "gym": "health-clubs", "restaurant": "restaurants", "salon": "beauty-salons", "beauty salon": "beauty-salons",
             "accountant": "accountants", "auto repair": "auto-repair", "veterinarian": "veterinarians"}


def category(industry: str) -> str:
    key = canonical(industry)
    if key in _CATEGORY:
        return _CATEGORY[key]
    slug = re.sub(r"[^a-z0-9]+", "-", key).strip("-")
    if slug.endswith(("s", "ing")):
        return slug
    return slug[:-1] + "ies" if re.search(r"[^aeiou]y$", slug) else slug + "s"


def seeds(industry: str, location: str) -> list[str]:
    m = _US_LOC.match(location or "")
    if not m:
        return []
    city, st = m.group(1).strip(), m.group(2).upper()
    slug = f"{re.sub(r'[^a-z0-9]+', '-', city.lower()).strip('-')}-{st.lower()}"
    if location_country(location) != "US":
        return []
    word = category(industry)
    return [
        f"https://www.superpages.com/{slug}/{word}",
        f"https://www.dexknows.com/{slug}/{word}",
        f"https://www.yellowpages.com/{slug}/{word}",
        f"https://www.hotfrog.com/search/{slug}/{quote_plus(industry.lower())}",
    ]


def location_country(location: str) -> Optional[str]:
    low = f" {(location or '').lower()}"
    m = _US_LOC.match(location or "")
    if m and m.group(2).upper() in _US_STATES:
        return "US"
    for code, words in _COUNTRY_WORDS.items():
        if any(w in low for w in words):
            return code
    return None


def _domains(location: str = "") -> list[str]:
    raw = os.getenv("LEADX_DIRECTORY_DOMAINS")
    doms = [d.strip() for d in raw.split(",") if d.strip()] if raw else list(DEFAULT_DOMAINS)
    country = location_country(location)
    return [d for d in doms if not country or DOMAIN_COUNTRY.get(d) in (None, country)]


async def searched_seeds(industry: str, location: str) -> list[str]:
    if not (os.getenv("SEARXNG_URL") or os.getenv("SERPER_API_KEY")):
        return []
    doms = _domains(location)
    results = await asyncio.gather(*[web_search(f"site:{d} {industry} {location}") for d in doms], return_exceptions=True)
    city = (location or "").split(",")[0].strip().lower()
    per_domain = int(os.getenv("LEADX_DIRECTORY_SEEDS_PER_DOMAIN", "6"))
    urls: list[str] = []
    for d, rows in zip(doms, results):
        if isinstance(rows, Exception):
            continue
        keep = [r["link"] for r in rows if _registrable(_domain(r["link"])) == d
                and (not city or city.replace(" ", "-") in r["link"].lower() or city in f"{r['title']} {r['snippet']}".lower())]
        urls += keep[:per_domain]
    return urls


def _key(rec: dict) -> str:
    phone = re.sub(r"\D", "", rec.get("phone") or "")[-10:]
    return phone or re.sub(r"\W+", "", (rec.get("name") or "").lower())


async def crawl_seed(url: str, *, seen: set[str], cap: int, sink: Optional[list] = None) -> list[dict]:
    out: list[dict] = []
    visited: set[str] = set()
    max_pages = int(os.getenv("LEADX_DIRECTORY_MAX_PAGES", "50"))
    page_url: Optional[str] = url
    while page_url and len(visited) < max_pages and len(out) < cap and norm_url(page_url) not in visited:
        visited.add(norm_url(page_url))
        html = await fetch_page(page_url)
        if not html:
            break
        parsed = parse_directory_page(html, page_url)
        domain = _registrable(_domain(page_url))
        fresh = 0
        for rec in parsed["businesses"]:
            k = _key(rec)
            if k and k not in seen:
                seen.add(k)
                rec["directory"] = domain
                out.append(rec)
                if sink is not None:
                    sink.append(rec)
                fresh += 1
        if not fresh:
            break
        page_url = parsed["next_url"]
    return out


async def fill_websites(recs: list[dict]) -> None:
    limit = int(os.getenv("LEADX_DIRECTORY_DETAIL_FETCH", "30"))
    todo: dict[str, list[dict]] = {}
    for rec in recs:
        d = rec.get("directory", "")
        if not rec.get("website") and rec.get("detail_url") and len(todo.setdefault(d, [])) < limit:
            todo[d].append(rec)

    async def _one_domain(items: list[dict]) -> None:
        for rec in items:
            if not domain_enabled(rec.get("directory", "")):
                return
            html = await fetch_page(rec["detail_url"])
            if html:
                detail = parse_detail_page(html, rec["detail_url"])
                for k in ("website", "email", "phone", "address"):
                    rec[k] = rec.get(k) or detail.get(k)

    await asyncio.gather(*[_one_domain(v) for v in todo.values()], return_exceptions=True)


async def discover_directories(industry: str, location: str, sink: Optional[list] = None) -> list[dict]:
    if os.getenv("LEADX_DIRECTORY_SCRAPING", "1") == "0":
        return []
    # Ensure good proxies are ready before the first directory fetch
    try:
        from app.integrations.prod.proxy_autostart import ensure_ready
        await asyncio.to_thread(ensure_ready, 20.0)
    except Exception as exc:
        logger.info("directory proxy wait skipped: %s", type(exc).__name__)
    cap = int(os.getenv("LEADX_DIRECTORY_MAX_LEADS", "2000"))
    urls = list(dict.fromkeys(seeds(industry, location) + await searched_seeds(industry, location)))
    by_domain: dict[str, list[str]] = {}
    for u in urls:
        by_domain.setdefault(_registrable(_domain(u)), []).append(u)

    async def _domain_run(us: list[str]) -> list[dict]:
        got: list[dict] = []
        seen: set[str] = set()
        for u in us:
            if len(got) >= cap:
                break
            got += await crawl_seed(u, seen=seen, cap=cap - len(got), sink=sink)
        return got

    runs = await asyncio.gather(*[_domain_run(us) for us in by_domain.values()], return_exceptions=True)
    recs = [r for run in runs if isinstance(run, list) for r in run]
    await fill_websites(recs)
    return recs[:cap]
