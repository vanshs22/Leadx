"""
Production Enricher cascade:
  1. Scrapling (primary, anti-bot)
  2. Crawl4AI (markdown, parallel)
  3. Firecrawl (last resort, key-pooled)
  4. Structured extraction (regex + optional ScrapeGraphAI)
"""
from __future__ import annotations

import asyncio
import contextvars
from datetime import datetime, timezone
import time
import html as html_lib
import json
import logging
from io import BytesIO
import os
import re
from typing import Optional
from urllib.parse import urljoin, urlparse

from app.integrations.prod import egress
from app.integrations.prod.key_pool import with_key_rotation, KeyPoolExhausted
from app.integrations.prod.utils import (
    extract_emails, extract_phones, is_valid_email, normalize_phone, extract_domain,
)

from app.integrations.prod.net_safety import assert_public_url, safe_get

logger = logging.getLogger("lead_engine.enricher")

BOOKING_PLATFORMS = [
    ("mindbody", "Mindbody"), ("vagaro", "Vagaro"), ("fresha", "Fresha"),
    ("booksy", "Booksy"), ("acuityscheduling", "Acuity"), ("calendly", "Calendly"),
    ("cal.com", "Cal.com"), ("square.site", "Square"), ("squareup", "Square"),
    ("zenoti", "Zenoti"), ("boulevard", "Boulevard"), ("booker", "Booker"),
    ("glofox", "Glofox"), ("schedulicity", "Schedulicity"), ("setmore", "Setmore"),
    ("simplybook", "SimplyBook"), ("styleseat", "StyleSeat"), ("treatwell", "Treatwell"),
]

# stealthy_headers=True runs browserforge's header generator per request (~10% of crawl CPU); a fixed browser UA is enough here.
_FETCH_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

try:  # scrapling regenerates browserforge headers on every get() (~2 ms CPU each); one set is enough for the process
    import functools
    import scrapling.engines.static as _sstatic
    _sstatic.generate_headers = functools.lru_cache(maxsize=4)(_sstatic.generate_headers)
except Exception as _exc:
    logging.getLogger("lead_engine.enricher").debug("scrapling header cache not installed: %s", _exc)

INSTAGRAM_RE = re.compile(r"instagram\.com/([a-zA-Z0-9._]+)")
FACEBOOK_RE = re.compile(r"facebook\.com/([a-zA-Z0-9.]+)")
LINKEDIN_RE = re.compile(r"linkedin\.com/company/([a-zA-Z0-9\-]+)")

CONTACT_PATHS = (
    "/contact", "/contact-us", "/contact-us/", "/about", "/about-us", "/team", "/staff",
    "/our-team", "/meet-the-team", "/services", "/locations", "/book", "/booking",
    "/appointments", "/get-started", "/schedule", "/request-an-appointment",
)
SECONDARY_MAX = 6  # homepage links considered per site before the sitemap merge; the old crawl fetched ~30 (mostly 404s)
CRAWL_RANK = tuple(re.compile(p, re.I) for p in ("contact|impressum|imprint", "about|our-story", "team|staff|owner|founder|manager|people|attorney|lawyer|doctor|dentist|provider|leadership", "service", "location|book|appointment", "career"))
_OUR_UA = "acelune"  # robots.txt group we honor before falling back to "*"


def _crawl_max_pages() -> int:
    return max(1, int(os.getenv("LEADX_CRAWL_MAX_PAGES", "12")))
CONTACT_FIRST = re.compile(r"(contact|about|team|staff)", re.I)
PROFILE_MAX = 12  # staff profile pages followed per site
_MAX_PAGE_CHARS = 1_500_000  # protects memory and time from a runaway page; real pages are far smaller
_ANCHOR = re.compile(r"<a\b[^>]*?href\s*=\s*[\"']([^\"'#]+)[^>]*>(.*?)</a>", re.I | re.S)
SECONDARY_HINTS = re.compile(r"(contact|about|team|staff|owner|founder|manager|service|location|book|appointment|career|impressum|imprint|our-story|people|attorney|lawyer|doctor|dentist|provider|leadership)", re.I)


def _detect_booking(html: str) -> tuple[bool, Optional[str]]:
    lower = (html or "").lower()
    for kw, name in BOOKING_PLATFORMS:
        if kw in lower:
            return True, name
    return False, None


def _extract_social(html: str) -> dict:
    social = {}
    ig = INSTAGRAM_RE.search(html or "")
    if ig and ig.group(1) not in ("p", "reel", "stories", "explore", "accounts"):
        social["instagram"] = ig.group(1)
    fb = FACEBOOK_RE.search(html or "")
    if fb:
        social["facebook"] = fb.group(1)
    li = LINKEDIN_RE.search(html or "")
    if li:
        social["linkedin"] = li.group(1)
    return social


# ---------------------------------------------------------------------------
# Fetch layers
# ---------------------------------------------------------------------------
async def _httpx_fetch(url: str, timeout: int, out: dict) -> dict:
    """Pooled keep-alive fetch with per-hop SSRF checks (net_safety.safe_get); no HTML tree is built."""
    r, err = await safe_get(url, timeout=timeout, headers=_FETCH_HEADERS)
    if r is not None and r.status_code < 400 and r.text:
        out.update(html=r.text, text=r.text, ok=True, method="httpx", status=r.status_code, error=None)
    elif r is not None:
        out.update(status=r.status_code, error=f"http_{r.status_code}")
    else:
        out["error"] = err
    return out


_JS_REDIRECT = re.compile(r"""(?:location(?:\.href)?\s*=\s*|http-equiv=["']refresh["'][^>]*content=["']\d+;\s*(?:url=)?)["']?([^"'\s>;]+)""", re.I)


async def _recover_fetch(url: str, timeout: int, out: dict) -> None:
    """One extra attempt for the common free fixes: JS/meta redirect stubs, homepage path 404, scheme/www flip, 429 backoff.
    Never touches captcha interstitials (sgcaptcha etc.): those are not bypassed."""
    p = urlparse(url)
    alt = None
    html = out.get("html") or ""
    if out["ok"] and len(html) < 800:
        m = _JS_REDIRECT.search(html)
        if m and "captcha" not in m.group(1).lower():
            alt = urljoin(url, m.group(1))
            if not _same_domain(alt, url):
                alt = None
    elif out.get("status") == 429:
        await asyncio.sleep(1.5)
        alt = url
    elif out.get("status") in (404, 410) and (p.path.strip("/") or p.query):
        alt = f"{p.scheme}://{p.netloc}/"
    elif out.get("status") is None and not str(out.get("error") or "").startswith("blocked"):
        host = p.netloc[4:] if p.netloc.startswith("www.") else "www." + p.netloc
        alt = f"{'http' if p.scheme == 'https' else 'https'}://{host}{p.path or '/'}"
    if alt and not await assert_public_url(alt):
        again = {"html": "", "text": "", "method": "httpx", "ok": False, "error": None, "status": None}
        await _httpx_fetch(alt, timeout, again)
        if again["ok"] and len(again["html"]) > len(html):
            out.update(again)


async def fetch_scrapling(url: str, timeout: int = 20, light: bool = False) -> dict:
    """Fast page fetch. Plain pooled httpx first; Scrapling only when the site refuses it (403/429/503/network error).

    SECURITY: every hop (including redirects) is validated as a public URL before it is requested, so a lead
    website can never make the server call localhost, private ranges or cloud metadata endpoints.
    light=True (secondary pages) never falls back to Scrapling. LEADX_FETCH_FAST=0 restores Scrapling-first.
    """
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("first_party_web")
    from app.integrations.prod import fetch_engine
    if fetch_engine.enabled():  # classified, history-aware cascade (docs/DATA_ENGINE.md); LEADX_FETCH_ENGINE=0 keeps the path below
        return await fetch_engine.acquire(url, light=light, timeout=timeout)
    out = {"html": "", "text": "", "method": "scrapling", "ok": False, "error": None, "status": None}
    blocked = await assert_public_url(url)
    if blocked:
        out["error"] = f"blocked:{blocked}"
        return out
    fast = os.getenv("LEADX_FETCH_FAST", "1") != "0"
    if light or fast:
        await _httpx_fetch(url, timeout, out)
        if not light:
            await _recover_fetch(url, timeout, out)
        err = str(out.get("error") or "")
        if out["ok"] or light or err.startswith("blocked") or out.get("status") in (404, 410, 451):
            return out
        out.update(ok=False, html="", text="")
    try:
        try:
            from scrapling.fetchers import AsyncFetcher
        except ImportError:
            from scrapling import AsyncFetcher  # compatibility with older 0.2.x
        fetcher = AsyncFetcher(auto_match=False)
        current = url
        page = None
        for _hop in range(6):
            proxy = await asyncio.to_thread(egress.proxy_for, current)
            page = await fetcher.get(
                current, timeout=timeout, follow_redirects=False, stealthy_headers=False, headers=_FETCH_HEADERS,
                **({"proxy": proxy} if proxy else {}),
            )
            code = getattr(page, "status", None)
            loc = None
            try:
                hdrs = getattr(page, "headers", None) or {}
                loc = hdrs.get("location") or hdrs.get("Location")
            except Exception:
                loc = None
            if code in (301, 302, 303, 307, 308) and loc:
                current = urljoin(current, str(loc))
                blocked = await assert_public_url(current)
                if blocked:
                    out["error"] = f"blocked_redirect:{blocked}"
                    return out
                continue
            break
        status = getattr(page, "status", None)
        html = getattr(page, "html", "") or getattr(page, "body", "") or ""
        html = html.decode("utf-8", "ignore") if isinstance(html, (bytes, bytearray)) else str(html)
        html = html[:2_500_000]
        text = ""
        if hasattr(page, "get_all_text"):
            try:
                text = page.get_all_text(separator=" ") or ""
            except Exception:
                text = ""
        out.update(html=html, text=text or html, ok=bool(html), status=status, error=None)
        if status is not None and int(status) >= 400:
            out["ok"] = False
            out["error"] = f"http_{status}"
    except Exception as e:
        logger.debug("scrapling fail %s: %s", url, e)
        if not fast:
            await _httpx_fetch(url, timeout, out)
        else:
            out["error"] = f"{out.get('error')}; scrapling={str(e)[:80]}"
    return out


def ensure_crawl4ai_dir() -> None:
    """Crawl4AI reads CRAWL4_AI_BASE_DIRECTORY at import, so call this before the first import. Never overrides a user value."""
    if os.environ.get("CRAWL4_AI_BASE_DIRECTORY"):
        return
    import tempfile
    home = os.path.join(os.path.expanduser("~"), ".crawl4ai")
    for d in (home, os.path.join(tempfile.gettempdir(), "leadx-crawl4ai")):
        try:
            os.makedirs(os.path.join(d, ".crawl4ai"), exist_ok=True)  # Crawl4AI appends .crawl4ai to the base dir
            os.environ["CRAWL4_AI_BASE_DIRECTORY"] = d if d != home else os.path.expanduser("~")
            return
        except OSError:
            continue


def crawl4ai_browser_config(url: str = ""):
    from crawl4ai import BrowserConfig
    proxy = egress.browser_proxy(url) if url else None
    config = BrowserConfig(browser_type="chromium", headless=True, verbose=False, **({"proxy_config": proxy} if proxy else {}))
    # Crawl4AI defaults to the installed Google Chrome channel; use the
    # Playwright-managed Chromium binary instead.
    config.chrome_channel = None
    return config


async def fetch_crawl4ai(url: str) -> dict:
    """Render a public page and return every useful result representation.

    Crawl4AI versions may expose ``markdown`` as a string or as a markdown
    result object. Keep cleaned HTML as well so JSON-LD, mailto/tel links, and
    navigation contacts are not lost when markdown generation is sparse.
    """
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("first_party_web")
    out = {"html": "", "text": "", "markdown": "", "method": "crawl4ai", "ok": False, "error": None}
    blocked = await assert_public_url(url)
    if blocked:
        out["error"] = f"blocked:{blocked}"
        return out
    try:
        ensure_crawl4ai_dir()
        from crawl4ai import AsyncWebCrawler, CacheMode, CrawlerRunConfig
        browser_config = await asyncio.to_thread(crawl4ai_browser_config, url)
        async with AsyncWebCrawler(config=browser_config, verbose=False) as crawler:
            seen: dict[str, bool] = {}

            async def gate(route):  # same per-request SSRF gate as fetch_engine._browser_fetch: redirects and subrequests included
                host = urlparse(route.request.url).hostname or ""
                if host not in seen:
                    seen[host] = not await assert_public_url(route.request.url)
                await (route.continue_() if seen[host] else route.abort())

            async def on_context(page, context, **kw):
                await context.route("**/*", gate)
                return page
            crawler.crawler_strategy.set_hook("on_page_context_created", on_context)
            # wait for the load event (not just DOM ready), allow slow pages, and scroll once for lazy content
            res = await crawler.arun(url=url, config=CrawlerRunConfig(wait_until="load", page_timeout=45000, delay_before_return_html=1.0, scan_full_page=True, cache_mode=CacheMode.BYPASS))
            markdown_value = getattr(res, "markdown", "") or ""
            if not isinstance(markdown_value, str):
                markdown_value = (
                    getattr(markdown_value, "raw_markdown", "")
                    or getattr(markdown_value, "fit_markdown", "")
                    or str(markdown_value)
                )
            html = getattr(res, "cleaned_html", "") or getattr(res, "html", "") or ""
            html = html if isinstance(html, str) else str(html)
            markdown = str(markdown_value)
            success = getattr(res, "success", True)
            out.update(
                html=html[:2_500_000],
                text=markdown[:2_500_000],
                markdown=markdown[:2_500_000],
                ok=bool(success is not False and (html or markdown)),
            )
            if success is False:
                out["error"] = str(getattr(res, "error_message", "crawl4ai_result_failed") or "crawl4ai_result_failed")[:500]
    except Exception as e:
        out["error"] = str(e)[:500]
        logger.debug("crawl4ai fail %s: %s", url, e)
    return out


def firecrawl_self_hosted_url() -> str:
    """Base URL of a self-hosted Firecrawl (FIRECRAWL_API_URL); '' = use the paid cloud API."""
    base = os.getenv("FIRECRAWL_API_URL", "").strip().rstrip("/")
    return base if base.startswith(("http://", "https://")) else ""


# Time budget for one enrichment. enrich_one is a sequential cascade (homepage, internal pages, contact pages, Serper,
# archive/Common Crawl recovery, Firecrawl) that only returns at the very end, and the pipeline wraps it in wait_for(): a lead
# whose homepage had already given an email and phone was discarded whenever a later optional stage ran long.
# With a budget set, optional stages start only if enough time remains and slow ones are capped, so the lead returns what it found.
_ENRICH_DEADLINE: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar("leadx_enrich_deadline", default=None)


_SKIPPED: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("leadx_enrich_skipped", default=None)


def set_enrich_budget(seconds: float):
    """Give the current context `seconds` to enrich; returns a token for reset_enrich_budget."""
    return _ENRICH_DEADLINE.set(time.monotonic() + max(0.0, float(seconds)))


def reset_enrich_budget(token) -> None:
    _ENRICH_DEADLINE.reset(token)


def _time_left() -> float:
    deadline = _ENRICH_DEADLINE.get()
    return float("inf") if deadline is None else deadline - time.monotonic()


async def _within_budget(coro, *, need: float, keep: float = 3.0, default=None):
    """Run an optional stage only when `need` seconds remain; cap it so `keep` seconds are left to return the result."""
    left = _time_left()
    skipped, step = _SKIPPED.get(), getattr(coro, "__name__", "step").strip("_")
    if left < need:
        coro.close()
        if skipped is not None:
            skipped.append(step)
        return default
    if left == float("inf"):
        return await coro
    try:
        return await asyncio.wait_for(coro, timeout=max(1.0, left - keep))
    except asyncio.TimeoutError:
        if skipped is not None:
            skipped.append(step)
        return default


async def fetch_firecrawl(url: str) -> dict:
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    self_hosted = firecrawl_self_hosted_url()
    assert_provider_allowed("self_hosted_firecrawl" if self_hosted else "paid_enrichment")
    out: dict = {"ok": False, "html": "", "markdown": "", "url": url}
    if self_hosted and egress.configured():
        # shortcut: a self-hosted Firecrawl reads from its own address, so it is off while a proxy is set up
        out["error"] = "blocked:self_hosted_firecrawl_has_no_proxy"
        return out
    blocked = await assert_public_url(url)
    if blocked:
        out["error"] = f"blocked:{blocked}"
        return out

    async def _call(api_key: str):
        import httpx
        async with egress.client(timeout=60.0) as client:
            resp = await client.post(
                f"{self_hosted or 'https://api.firecrawl.dev'}/v2/scrape",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "url": url,
                    "formats": ["markdown", "html"],
                    "onlyMainContent": False,
                    "waitFor": 750,
                },
            )
            if resp.status_code in (402, 429):
                raise Exception(f"Firecrawl quota: {resp.status_code}")
            resp.raise_for_status()
            payload = resp.json() or {}
            data = payload.get("data") or payload
            return data.get("html") or "", data.get("markdown") or ""

    try:
        # Self-hosted Firecrawl needs no key (a key is sent only if one is configured); the paid cloud uses the rotating key pool.
        html, md = await (_call(os.getenv("FIRECRAWL_API_KEY", "") or "self-hosted") if self_hosted else with_key_rotation("firecrawl", _call))
        out.update(html=html, markdown=md, ok=bool(html or md))
    except (KeyPoolExhausted, Exception) as e:
        out["error"] = str(e)
        logger.debug("firecrawl fail %s: %s", url, e)
    return out


def _normalize_website_url(website: str) -> str:
    value = (website or "").strip()
    if not value:
        return ""
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    return value


def _extract_structured_contacts(content: str) -> tuple[list[str], list[str]]:
    """Extract contact data that normal text regexes can miss (mailto/tel/JSON-LD)."""
    src = html_lib.unescape(content or "")
    emails: list[str] = []
    phones: list[str] = []

    for raw in re.findall(r"mailto:([^\"'?>#\s]+)", src, re.I):
        raw = raw.replace("%40", "@").strip()
        if is_valid_email(raw) and raw.lower() not in {x.lower() for x in emails}:
            emails.append(raw)
    for raw in re.findall(r"tel:([^\"'?>#\s]+)", src, re.I):
        if normalize_phone(raw):
            phones.append(raw)

    # JSON-LD often carries the exact Organization/LocalBusiness contact info.
    for blob in re.findall(r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", src, re.I | re.S):
        try:
            data = json.loads(blob.strip())
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key in ("email", "telephone"):
                    val = item.get(key)
                    vals = val if isinstance(val, list) else [val]
                    for v in vals:
                        if not v:
                            continue
                        if key == "email" and is_valid_email(str(v)) and str(v).lower() not in {x.lower() for x in emails}:
                            emails.append(str(v))
                        elif key == "telephone" and normalize_phone(str(v)):
                            phones.append(str(v))
                for v in item.values():
                    if isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(item, list):
                stack.extend(item)

    return emails[:20], phones[:5]


_AD_TAGS = ("googleadservices.com", "'aw-", '"aw-', "fbq(", "connect.facebook.net/en_us/fbevents", "ads-twitter.com", "snaptr(", "ttq.load")
_FORM = re.compile(r"""<form\b(?:(?!</form>).){0,6000}?(?:type=["']?email|<textarea)""", re.S)
_FORM_SERVICES = ("hsforms", "hbspt.forms", "typeform.com", "jotform", "wpcf7", "gform_", "wpforms", "formstack", "cognitoforms", "forms.gle")


def site_facts(html: str) -> dict:
    """What the live home page itself shows. Empty when we did not get the real page: unknown, never "broken"."""
    low = html.lower()
    if "<head" not in low or len(low) < 500:
        return {}
    return {"mobile_friendly": bool(re.search(r"""name=["']?viewport""", low)),
            "has_contact_form": bool(_FORM.search(low)) or any(s in low for s in _FORM_SERVICES),
            "has_title": bool(re.search(r"<title[^>]*>\s*[^<\s]", low)),
            "has_description": bool(re.search(r"""(?:name|property)=["']?(?:og:)?description""", low)),
            "runs_ads": any(t in low for t in _AD_TAGS),
            "online_booking": _detect_booking(low)[1],
            "chat_widget": any(t in low for t in _CHAT),
            "online_payments": any(t in low for t in _PAY),
            "tap_to_call": bool(re.search(r"""href=["']tel:""", low)),
            "checked_at": datetime.now(timezone.utc).isoformat()}


_CHAT = ("intercom", "drift.com", "tawk.to", "livechatinc", "crisp.chat", "tidio", "zendesk.com/embeddable", "podium.com", "birdeye.com", "hs-scripts.com")
_PAY = ("js.stripe.com", "paypal.com/sdk", "squareup.com", "square.site", "checkout.shopify", "clover.com", "klarna", "affirm.com", "gocardless")
_LEADER = re.compile(r"(?i)\b(owner|founder|ceo|president|principal|proprietor|partner|director|manager)\b")
OWNER_EXTRA_PAGES = 4


def _join_people(*groups) -> list[dict]:
    """One entry a person across pages and sources; a later one only fills what the earlier one lacks."""
    people: dict[str, dict] = {}
    for p in (x for group in groups for x in group or []):
        have = people.setdefault(re.sub(r"^dr\.?\s+|,.*$", "", str(p.get("name") or "").lower()), dict(p))
        have.update({k: v for k, v in p.items() if v and not have.get(k)})
    return list(people.values())[:60]


def _decision_makers(parsed: dict) -> list[dict]:
    """The people on the website who decide, plus those a search named."""
    leaders = [p for p in parsed.get("people") or [] if _LEADER.search(str(p.get("title") or ""))]
    return _join_people(leaders, parsed.get("decision_makers"))[:10]


def _pick_owner(people: list[dict], company: str = "") -> Optional[str]:
    """The most credible owner: an explicit owner/founder title first, then a partner, director or doctor. A person without such a
    title stays in ``people``: a blog author or office manager is not the owner, and a wrong name in an email is worse than none.
    ``company`` (name or domain): someone whose surname the business carries, "Craig Ewing" at Ewing Law, owns it."""
    label = re.sub(r"[^a-z]", "", company.lower())
    def rank(p: dict) -> int:
        surname = re.sub(r"[^a-z]", "", str(p["name"]).split()[-1].lower())
        if p.get("title") and len(surname) >= 4 and surname in label:
            return 0
        title = re.sub(r"(?i)\b(vice|assistant|associate|deputy|regional|marketing|medical)[\s-]+(to\s+)?(the\s+)?(president|principal|director|partner|owner|ceo|dentist)", "", str(p.get("title") or ""))
        if re.search(r"\b(owner|(co-?)?founder|founding|ceo|president|principal|proprietor)\b", title, re.I):
            return 0
        if re.search(r"\bmanaging (partner|director|member)\b", title, re.I):
            return 1
        title = re.sub(r"(?i)\bdirector of [a-z]+", "", title)  # "Director of Operations" runs a department, not the firm
        return 2 if re.search(r"\bdr\b|dentist|doctor|physician|\bdirector\b|\bpartner\b", title, re.I) else 9
    ranked = sorted((p for p in people if p.get("name") and rank(p) < 9), key=rank)
    if not ranked:
        return None
    # A page listing three or more doctors or partners and no owner is a chain or a large practice: picking one would be a guess.
    if rank(ranked[0]) == 2 and len({str(p["name"]).split()[-1].lower() for p in ranked}) >= 3:
        return None
    best = ranked[0]["name"]
    # "Barr McAuley" and "Sarah Barr McAuley" are one person: keep the full name
    return max((str(p["name"]) for p in people if str(p.get("name") or "").endswith(" " + best)), key=len, default=best)


def _parse_content(content: str, page_url: str = "") -> dict:
    """Typed extraction (see field_extract). Keeps the legacy keys; adds evidence, full social URLs, people and JSON-LD facts."""
    from app.integrations.prod.field_extract import extract_all
    normalized = html_lib.unescape(content or "")
    found = extract_all(normalized, page_url)
    emails = [e["value"] for e in found["emails"]][:20]
    phones = [p["value"] for p in found["phones"]]
    has_booking, platform = _detect_booking(normalized)
    legacy_social = _extract_social(normalized)
    social = {k: v["handle"] for k, v in found["social"].items() if v["platform"] != "whatsapp"}
    for k, v in legacy_social.items():  # legacy handle keys only fill platforms the typed pass did not classify
        social.setdefault(k, v)
    biz = found["business"]
    if page_url:
        for item in (*found["emails"], *found["phones"], *found["people"]):
            item["page"] = page_url
    owner = _pick_owner(found["people"], urlparse(page_url).netloc)
    return {
        "emails": emails,
        "email": emails[0] if emails else None,
        "email_valid": is_valid_email(emails[0]) if emails else None,
        "phone_from_web": phones[0] if phones else None,
        "phones": phones[:10],
        "has_booking": has_booking,
        "booking_platform": platform,
        "social_links": social,
        "social_urls": {k: v["url"] for k, v in found["social"].items()},
        "link_hubs": found["link_hubs"],
        "services": [],
        "owner_name": owner,
        "people": found["people"],
        "address_parsed": found["address"],
        "business_jsonld": biz,
        "field_evidence": {
            "emails": found["emails"][:10], "phones": found["phones"][:10],
            "rejected": found["rejected"],
        },
    }


def _same_domain(url: str, base: str) -> bool:
    try:
        return urlparse(url).netloc.lower().replace('www.', '') == urlparse(base).netloc.lower().replace('www.', '')
    except Exception:
        return False


def parse_robots(text: str) -> tuple[list[str], list[str]]:
    """(Disallow patterns for our user agent, Sitemap URLs). The group named for us wins over "*".
    shortcut: Allow lines and crawl-delay are ignored (only stricter, never looser than the file says); upgrade if a site needs Allow carve-outs."""
    groups: dict[str, list[str]] = {}
    agents: list[str] = []
    in_rules = False
    sitemaps: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        key, _, val = line.partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "user-agent":
            if in_rules:
                agents, in_rules = [], False
            agents.append(val.lower())
            groups.setdefault(val.lower(), [])
        elif key in ("disallow", "allow"):
            in_rules = True
            if key == "disallow" and val:
                for a in agents:
                    groups[a].append(val)
        elif key == "sitemap" and val:
            sitemaps.append(val)
    mine = next((g for a, g in groups.items() if a == _OUR_UA), None)
    return (mine if mine is not None else groups.get("*", [])), sitemaps


def robots_allows(path_and_query: str, disallow: list[str]) -> bool:
    for pat in disallow:
        rx = re.escape(pat).replace(r"\*", ".*")
        if rx.endswith(r"\$"):
            rx = rx[:-2] + "$"
        if re.match(rx, path_and_query):
            return False
    return True


def parse_sitemap(xml: str) -> tuple[list[str], list[str]]:
    """(page URLs, child sitemap URLs). A <sitemapindex> yields children, a <urlset> yields pages."""
    import html as _html
    locs = [_html.unescape(u.strip()) for u in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", xml or "", re.I)]
    return ([], locs) if re.search(r"<sitemapindex", xml or "", re.I) else (locs, [])


def _crawl_rank(url: str) -> int:
    path = urlparse(url).path
    return next((i for i, rx in enumerate(CRAWL_RANK) if rx.search(path)), len(CRAWL_RANK))


def _crawl_order(urls: list[str]) -> list[str]:
    """Two pages of each kind first (contact, about, team, ...), short paths before deep ones, then everything else."""
    seen: dict[int, int] = {}
    keyed = []
    for u in sorted(urls, key=lambda x: (_crawl_rank(x), urlparse(x).path.strip("/").count("/"))):
        rank = _crawl_rank(u)
        seen[rank] = seen.get(rank, 0) + 1
        keyed.append((seen[rank] > 2, u))
    return [u for later in (False, True) for flag, u in keyed if flag is later]


async def home_allowed(url: str) -> bool:
    """False when robots.txt closes this address to automated readers: the site is then not read at all."""
    u = urlparse(url)
    try:
        robots = await fetch_scrapling(f"{u.scheme}://{u.netloc}/robots.txt", timeout=8, light=True)
    except Exception:
        return True  # robots.txt unreachable: same as no robots.txt
    disallow = parse_robots(robots.get("html") or "" if robots.get("ok") else "")[0]
    return robots_allows(u.path or "/", disallow)


async def _sitemap_plan(base_url: str) -> tuple[list[str], list[str]]:
    """(robots Disallow patterns, same-domain sitemap URLs matching SECONDARY_HINTS). Sitemap index followed one level, 3 children max."""
    root = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
    robots, first = await asyncio.gather(fetch_scrapling(root + "/robots.txt", timeout=8, light=True), fetch_scrapling(root + "/sitemap.xml", timeout=8, light=True))
    disallow, listed = parse_robots(robots.get("html") or "" if robots.get("ok") else "")
    pages: list[str] = []
    docs = [first.get("html") or "" if first.get("ok") else ""]
    extra = [u for u in dict.fromkeys(listed) if _same_domain(u, base_url) and u.rstrip("/") != root + "/sitemap.xml"][:2]
    docs += [d.get("html") or "" for d in await asyncio.gather(*(fetch_scrapling(u, timeout=8, light=True) for u in extra)) if d.get("ok")]
    children: list[str] = []
    for d in docs:
        p, c = parse_sitemap(d)
        pages += p; children += c
    kids = [u for u in dict.fromkeys(children) if _same_domain(u, base_url)][:3]
    for d in await asyncio.gather(*(fetch_scrapling(u, timeout=8, light=True) for u in kids)):
        if d.get("ok"):
            pages += parse_sitemap(d.get("html") or "")[0]
    return disallow, [u for u in dict.fromkeys(pages) if _same_domain(u, base_url) and SECONDARY_HINTS.search(urlparse(u).path)]


def _link_text_ranks(base_url: str, html: str) -> dict[str, int]:
    """Same-site pages whose link says contact, about or team, whatever their address looks like (/p/77 "Contact us")."""
    out: dict[str, int] = {}
    for href, inner in _ANCHOR.findall(html or ""):
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", inner)).strip()
        rank = next((i for i, rx in enumerate(CRAWL_RANK[:3]) if rx.search(text)), None) if 0 < len(text) <= 40 else None
        url = urljoin(base_url, href.strip()).split("#", 1)[0]
        if rank is not None and url.startswith("http") and _same_domain(url, base_url) and url.rstrip("/") != base_url.rstrip("/"):
            out[url] = min(rank, out.get(url, rank))
    return out


def _profile_urls(base_url: str, html: str) -> list[str]:
    """Links to one person's page: the link text is a name and that name is in the address (/bill-brittan/ "Bill Brittan")."""
    from app.integrations.prod.field_extract import _clean_person
    out: list[str] = []
    for href, inner in _ANCHOR.findall(html or ""):
        text = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", inner))).strip()
        name = _clean_person(re.sub(r",.*$", "", text)) if 0 < len(text) <= 60 else None
        url = urljoin(base_url, href.strip()).split("#", 1)[0]
        if name and url.startswith("http") and _same_domain(url, base_url) and name.split()[-1].lower() in urlparse(url).path.lower():
            out.append(url)
    return list(dict.fromkeys(out))


def _secondary_urls(base_url: str, html: str, guess: bool = True, limit: int = SECONDARY_MAX) -> list[str]:
    """Contact/about-style pages: links the homepage actually has first, guessed paths only after them."""
    found: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> None:
        clean = url.split('#', 1)[0].strip()
        if not clean.startswith(('http://', 'https://')) or not _same_domain(clean, base_url):
            return
        if clean.rstrip('/') == base_url.rstrip('/') or clean in seen:
            return
        seen.add(clean); found.append(clean)
    for href in re.findall(r"(?:href|data-href)\s*=\s*[\"']([^\"']+)[\"']", html or '', re.I):
        if SECONDARY_HINTS.search(href):
            add(urljoin(base_url, href))
    if len(found) > limit:
        found = [u for u in found if CONTACT_FIRST.search(u)] + [u for u in found if not CONTACT_FIRST.search(u)]
    found = found[:limit]
    if guess:
        for path in CONTACT_PATHS:
            add(urljoin(base_url.rstrip('/') + '/', path.lstrip('/')))
    return found


async def _fetch_secondary_pages(base_url: str, html: str, use_firecrawl_for_secondary: bool = False,
                                 tried: Optional[set] = None, guessed: bool = False, stats: Optional[dict] = None) -> tuple[str, list[str]]:
    """First pass: homepage links merged with sitemap.xml URLs (robots.txt honored), contact/about/team/service/location first, up to
    LEADX_CRAWL_MAX_PAGES (12), same domain, within LEADX_CRAWL_BUDGET_S (25). Falls back to 4 guessed paths if nothing is linked or listed.
    Staff profiles linked from those pages are followed too (PROFILE_MAX). guessed=True: the other guessed paths.
    ``stats`` receives sitemap_urls (used from the sitemap), parsed [(url, facts of that page)], failed [url] and skipped (pages known but not read)."""
    stats = stats if stats is not None else {}
    stats.setdefault("parsed", []); stats.setdefault("failed", [])
    tried = tried if tried is not None else set()
    budget = float(os.getenv("LEADX_CRAWL_BUDGET_S", "25"))
    t0 = time.monotonic()
    disallow: list[str] = []
    mapped: list[str] = []
    named: list[str] = []
    if not guessed:
        try:
            disallow, mapped = await asyncio.wait_for(_sitemap_plan(base_url), timeout=min(12, budget))
        except Exception as exc:  # no sitemap or a slow one never blocks the crawl
            logger.debug("sitemap plan failed: %s", type(exc).__name__)
    allowed = lambda u: robots_allows(urlparse(u).path + ("?" + urlparse(u).query if urlparse(u).query else ""), disallow)
    if guessed:  # the sitemap plan is skipped on this pass, but robots.txt still applies
        try:
            robots = await fetch_scrapling(f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}/robots.txt", timeout=8, light=True)
            disallow = parse_robots(robots.get("html") or "" if robots.get("ok") else "")[0]
        except Exception as exc:
            logger.debug("robots fetch failed: %s", type(exc).__name__)
        urls = [u for u in _secondary_urls(base_url, '', guess=True) if u not in tried and allowed(u)][:SECONDARY_MAX]
    else:
        by_text = _link_text_ranks(base_url, html)
        linked = _secondary_urls(base_url, html, guess=False, limit=10_000)
        named = [u for u in sorted(by_text, key=by_text.get) if u not in linked and allowed(u)][:4]
        merged = [u for u in dict.fromkeys(linked + [u for u in mapped if u.rstrip('/') != base_url.rstrip('/')]) if allowed(u)]
        urls = (named + _crawl_order(merged))[:_crawl_max_pages()] or [u for u in _secondary_urls(base_url, '', guess=True)[:4] if allowed(u)]
        stats["sitemap_urls"] = [u for u in urls if u in mapped and u not in linked]
        stats["skipped"] = len(named) + len(merged) - len([u for u in urls if u in merged or u in named])
    tried.update(urls)
    if not urls:
        return '', []
    sem = asyncio.Semaphore(SECONDARY_MAX)
    asked: set[str] = set()
    profiles: list[str] = []
    async def one(url: str):
        async with sem:
            page = await fetch_scrapling(url, timeout=12, light=True)
            content = (page.get('html') or page.get('text') or '') if page.get('ok') else ''
            # Contact pages are often where the actual phone/email lives. If
            # the primary fetcher is blocked by the site, give Firecrawl one
            # chance to render that specific page instead of silently dropping
            # it. This keeps the fast Scrapling path as the default while
            # making domain-deep enrichment resilient.
            if not content and use_firecrawl_for_secondary:
                try:
                    fc = await fetch_firecrawl(url)
                    content = '\n'.join(x for x in (fc.get('html'), fc.get('markdown')) if x)
                except Exception:
                    content = ''
            content = content[:_MAX_PAGE_CHARS]
            return url, content, await asyncio.to_thread(_parse_content, content, url) if content else None
    # People and contact pages (and one careers page) first; service and location pages only if a contact is still missing.
    core = [u for u in urls if u in named or _crawl_rank(u) <= 2][:6] + [u for u in urls if CRAWL_RANK[-1].search(urlparse(u).path)][:1]
    core = list(dict.fromkeys(core))
    tasks = []
    done_rows = lambda: [t.result() for t in tasks if t.done() and not t.cancelled() and not t.exception()]
    for wave in (core, None, [u for u in urls if u not in core]):
        if wave is None:  # profiles linked from the pages just read
            found = [p for url, content, _ in [(base_url, html, None), *done_rows()] for p in _profile_urls(url, content)]
            wave = [u for u in dict.fromkeys(found) if u not in tried and allowed(u) and u.rstrip("/") != base_url.rstrip("/")][:0 if guessed else PROFILE_MAX]
            tried.update(wave)
            profiles = wave
        left = budget - (time.monotonic() - t0)
        if not wave or (tasks and left <= 1):
            continue
        if wave is not core and wave is not profiles and tasks:
            known = [await asyncio.to_thread(_parse_content, html or "", base_url), *(facts for _, _, facts in done_rows() if facts)]
            if any(k.get("email") for k in known) and any(k.get("phone_from_web") for k in known):
                if any(k.get("owner_name") for k in known):
                    break
                wave = wave[:OWNER_EXTRA_PAGES]  # only the owner is still missing: a few more pages, not all of them
        asked.update(wave)
        batch = [asyncio.ensure_future(one(u)) for u in wave]
        tasks += batch
        _, pending = await asyncio.wait(batch, timeout=max(left, 1))
        for t in pending:  # per-site time budget: keep what finished, drop the stragglers
            t.cancel()
    chunks, used = [], []
    for url, content, facts in done_rows():
        if content:
            chunks.append(content); used.append(url)
            stats["parsed"].append((url, facts))
    stats["failed"] += [u for u in tried if u not in used and u in asked]
    if not guessed:  # price lists and brochures, only while a contact is still missing
        known = [await asyncio.to_thread(_parse_content, html or "", base_url), *(facts for _, _, facts in done_rows() if facts)]
        if not (any(k.get("email") for k in known) and any(k.get("phone_from_web") for k in known)):
            for url, content in await _read_pdfs(base_url, [(base_url, html or ""), *zip(used, chunks)], allowed):
                chunks.append(content); used.append(url)
                stats["parsed"].append((url, await asyncio.to_thread(_parse_content, content, url)))
        known = [await asyncio.to_thread(_parse_content, html or "", base_url), *(facts for _, _, facts in done_rows() if facts)]
        if not any(k.get("email") for k in known):
            for url, emails in await _legal_page_emails(base_url, html, one, allowed):
                chunks.append(" ".join(f'<a href="mailto:{e}">{e}</a>' for e in emails)); used.append(url)
                stats["parsed"].append((url, {"email": emails[0], "emails": emails}))
    return '\n'.join(chunks), used


async def _legal_page_emails(base_url: str, html: str, read, allowed) -> list[tuple[str, list[str]]]:
    """(url, addresses) from the privacy and terms pages, where a small business often prints its only one.
    Only its own domain or a free mailbox is taken: those pages also name regulators and software vendors."""
    from app.integrations.prod.contact_quality import _FREEMAIL, site_domain
    links = [urljoin(base_url, h).split("#", 1)[0] for h in re.findall(r"""href=["']([^"']*(?:privacy|terms)[^"']*)["']""", html or "", re.I)]
    links = [u for u in dict.fromkeys(links) if _same_domain(u, base_url) and allowed(u)][:2]
    ours, out = {site_domain(base_url), *_FREEMAIL}, []
    for url, _, facts in await asyncio.gather(*(read(u) for u in links)):
        emails = [e for e in (facts or {}).get("emails") or [] if site_domain("https://" + e.rsplit("@", 1)[-1]) in ours]
        if emails:
            out.append((url, emails))
    return out


PDF_MAX_FILES, PDF_MAX_PAGES = 2, 10


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(data)).pages[:PDF_MAX_PAGES])


async def _read_pdfs(base_url: str, pages: list[tuple[str, str]], allowed) -> list[tuple[str, str]]:
    """(url, text as simple HTML) for PDFs the site links to on its own domain. A broken or huge file is skipped."""
    from app.integrations.prod.net_safety import safe_get
    host = urlparse(base_url).netloc.lower().removeprefix("www.")
    links = [urljoin(url, html_lib.unescape(h)) for url, content in pages for h in re.findall(r"""href=["']([^"'#]+\.pdf(?:\?[^"'#]*)?)["'#]""", content, re.I)]
    out = []
    for url in [u for u in dict.fromkeys(links) if urlparse(u).netloc.lower().removeprefix("www.") == host and allowed(u)][:PDF_MAX_FILES]:
        response, error = await safe_get(url, timeout=12)
        if error or response.status_code != 200 or not response.content.startswith(b"%PDF"):
            continue
        try:
            text = await asyncio.wait_for(asyncio.to_thread(_pdf_text, response.content), timeout=10)
        except Exception as exc:
            logger.debug("pdf unreadable: %s", type(exc).__name__)
            continue
        out.append((url, "".join(f"<p>{html_lib.escape(line)}</p>" for line in text.splitlines() if line.strip())[:_MAX_PAGE_CHARS]))
    return out


_FREE_MAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com", "icloud.com", "dr.com", "live.com", "msn.com"}


def _email_belongs(email: str, site_domain: Optional[str], name: str) -> bool:
    """Search snippets are full of other businesses' addresses (directories, parent companies). Keep an address only if it is
    on the lead's own domain, or a free-mail address whose local part carries a word of the business name."""
    local, dom = email.lower().rsplit("@", 1)
    from app.integrations.prod.field_extract import _TEMPLATE_LOCAL, _TEMPLATE_UNLESS_OWN
    if _TEMPLATE_LOCAL.match(local) or local in _TEMPLATE_UNLESS_OWN:
        return False  # template text from a "how to find emails" snippet
    site = (site_domain or "").lower().removeprefix("www.")
    if site and (dom == site or dom.endswith("." + site) or site.endswith("." + dom)):
        return True
    words = [w for w in re.findall(r"[a-z]{4,}", (name or "").lower()) if w not in {"dental", "dentist", "dentistry", "clinic", "center", "group"}]
    return dom in _FREE_MAIL and any(w in local for w in words)


def _about_business(item: dict, name: str, city: Optional[str], domain: Optional[str]) -> bool:
    """A search result is about this business when it sits on its domain, or names every distinctive word of the business name
    (and its city when known). Other companies' LinkedIn people, directories and parent brands fail this."""
    from app.integrations.prod.entity_resolution import _name_tokens
    link = (item.get("link") or "").lower()
    dom = (domain or "").lower().removeprefix("www.")
    if dom and re.search(r"(^|[/.@])" + re.escape(dom) + r"([/:?#]|$)", link):
        return True
    blob = " ".join(str(item.get(k) or "") for k in ("title", "snippet")).lower()
    words = set(re.findall(r"[a-z0-9]+", blob))
    toks = _name_tokens(name)
    if not toks or not toks <= words:
        return False
    return not city or city.lower() in blob or bool(dom and dom in blob)


async def _serper_contact_fallback(name: str, city: Optional[str], domain: Optional[str]) -> dict:
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("serper_search")
    if not name:
        return {}
    try:
        loc = f' {city}' if city else ''
        queries = []
        if domain:
            queries += [f'site:{domain} (contact OR email OR owner OR founder OR manager)', f'site:{domain} (team OR staff OR about)']
        queries += [f'"{name}"{loc} owner founder manager', f'"{name}"{loc} email contact', f'"{name}"{loc} phone', f'"{name}"{loc} site:linkedin.com/in']
        emails, phones, owners, social = [], [], [], {}
        from app.integrations.prod.web_search import web_search
        # Queries run together (web_search paces Serper itself); SearXNG first, Serper only if SearXNG is unavailable.
        for rows in await asyncio.gather(*(web_search(q, max_pages=1) for q in queries[:6]), return_exceptions=True):
            if isinstance(rows, BaseException):
                continue
            for item in rows:
                if not _about_business(item, name, city, domain):
                    continue
                blob = ' '.join(str(item.get(k) or '') for k in ('title','snippet','link'))
                for email in extract_emails(blob):
                    if email not in emails and _email_belongs(email, domain, name): emails.append(email)
                for ph in extract_phones(' '.join(str(item.get(k) or '') for k in ('title', 'snippet'))):
                    if ph not in phones: phones.append(ph)
                link = item.get('link') or ''
                if 'linkedin.com/in/' in link and len(owners) < 5 and link.split('?')[0] not in {o['linkedin_url'] for o in owners}:
                    title = item.get('title') or ''
                    owners.append({'name': title.split('-')[0].split('|')[0].strip()[:120], 'title': title[:200], 'linkedin_url': link.split('?')[0]})
                if 'instagram.com/' in link and 'instagram' not in social: social['instagram'] = link.split('?')[0]
                if 'facebook.com/' in link and 'facebook' not in social: social['facebook'] = link.split('?')[0]
        return {'emails': emails[:10], 'phones': phones[:5], 'decision_makers': owners[:5], 'social_links': social}
    except Exception as e:
        logger.debug('Serper contact fallback failed for %s: %s', name, e)
        return {}


async def _try_contact_pages(base_url: str, already_emails: list, tried: Optional[set] = None) -> dict:
    if already_emails:
        return {}
    stats: dict = {}
    combined, used = await _fetch_secondary_pages(base_url, '', tried=tried, guessed=True, stats=stats)
    if not combined:
        return {}
    parsed: dict = {}
    for _, facts in stats["parsed"]:
        parsed = _merge_parsed(parsed, facts)
    parsed['secondary_pages'] = used
    return parsed


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def _merge_parsed(base: dict, extra: dict) -> dict:
    base = dict(base or {})
    base["emails"] = list(dict.fromkeys((base.get("emails") or []) + (extra.get("emails") or [])))[:20]
    base["email"] = base["emails"][0] if base["emails"] else base.get("email")
    base["email_valid"] = is_valid_email(base["email"]) if base.get("email") else None
    base["phone_from_web"] = base.get("phone_from_web") or extra.get("phone_from_web")
    base["phones"] = list(dict.fromkeys((base.get("phones") or []) + (extra.get("phones") or [])))[:10]
    base["has_booking"] = bool(base.get("has_booking") or extra.get("has_booking"))
    base["booking_platform"] = base.get("booking_platform") or extra.get("booking_platform")
    base["social_links"] = {**(base.get("social_links") or {}), **(extra.get("social_links") or {})}
    base["services"] = list(dict.fromkeys((base.get("services") or []) + (extra.get("services") or [])))
    base["people"] = _join_people(base.get("people"), extra.get("people"))
    base["owner_name"] = _pick_owner(base["people"], " ".join({urlparse(str(p.get("page") or "")).netloc for p in base["people"]})) or base.get("owner_name") or extra.get("owner_name")
    for key in ("social_urls", "business_jsonld"):  # first page wins, later pages fill what it lacks
        base[key] = {**(extra.get(key) or {}), **(base.get(key) or {})}
    base["address_parsed"] = base.get("address_parsed") or extra.get("address_parsed")
    base["link_hubs"] = list(dict.fromkeys((base.get("link_hubs") or []) + (extra.get("link_hubs") or [])))[:5]
    mine, theirs, joined = base.get("field_evidence") or {}, extra.get("field_evidence") or {}, {}
    for key in ("emails", "phones", "rejected"):
        by_value: dict = {}
        for item in (mine.get(key) or []) + (theirs.get(key) or []):
            old = by_value.get(item["value"])
            if not old or item.get("confidence", 0) > old.get("confidence", 0):
                by_value[item["value"]] = item
        joined[key] = list(by_value.values())[:40]
    base["field_evidence"] = joined
    return base


def _gap_reasons(parsed: dict, site_ok: bool, category: Optional[str], failed: list[str]) -> dict:
    """Why each empty contact field is empty, so a blank is never unexplained."""
    evidence = parsed.get("field_evidence") or {}
    wrong = {r.get("field") for r in evidence.get("rejected") or [] if r.get("reason") not in ("image_filename", "not_a_profile_url")}
    values = {"email": parsed.get("email"), "phone": parsed.get("phone_from_web"), "owner_name": parsed.get("owner_name"), "address": parsed.get("address_parsed"),
              "hours": (parsed.get("business_jsonld") or {}).get("hours")}
    def why(field: str) -> str:
        if not site_ok:
            from app.integrations.prod.fetch_classify import NETWORK_CATEGORIES
            return "site_refused" if category and category not in NETWORK_CATEGORIES else "site_unreachable"
        return "rejected_as_wrong" if field in wrong else "page_failed" if failed else "not_on_site"
    return {f: why(f) for f, v in values.items() if not v}


_JS_SHELL = re.compile(r"(enable javascript|<noscript[^>]*>.{0,200}javascript|id=[\"']root[\"']\s*></div>|id=[\"']__next[\"']\s*></div>|window\.__NUXT__|you need to enable)", re.I | re.S)


def _needs_rendering(content: str) -> bool:
    """True when what we fetched looks like an unrendered page, so a paid renderer could add something."""
    text = re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", content or ""))
    return len(re.sub(r"\s+", " ", text).strip()) < 1200 or bool(_JS_SHELL.search(content or ""))


async def enrich_one(website: str, use_crawl4ai: bool = True, use_firecrawl: bool = True, company_name: Optional[str] = None, city: Optional[str] = None, hints: Optional[dict] = None) -> dict:
    """
    Full enrichment cascade for one URL. ``hints`` (phone, email, address, social_links, region) from discovery drive alternative-source
    recovery and identity matching when the site itself cannot be read.

    Returns dict ready for enrichment table upsert.
    """
    from app.integrations.prod.discovery_runtime import assert_provider_allowed
    assert_provider_allowed("external_lead_generation")
    skipped: list[str] = []  # steps left out for lack of time; the second pass runs them
    _SKIPPED.set(skipped)
    empty = {
        "website": website,
        "email": None, "email_valid": None, "emails": [],
        "phone_from_web": None, "has_booking": False, "booking_platform": None,
        "services": [], "social_links": {}, "owner_name": None,
        "markdown_summary": None, "raw_extraction": {},
        "enrichment_method": None, "enrichment_ok": False, "error": None,
    }
    website = _normalize_website_url(website)
    empty["website"] = website or empty["website"]
    if not website:
        empty["error"] = "invalid_url"
        return empty
    if not await home_allowed(website):
        empty["error"] = "robots_disallowed"
        return empty

    # Fetch the homepage with the fast HTTP scraper and browser/JS scraper in
    # parallel, then MERGE their output. The old implementation used
    # `md or html`, so a successful Crawl4AI result could hide contact details
    # that were present in Scrapling's raw HTML.
    scrap_task = asyncio.create_task(fetch_scrapling(website))
    crawl_task = asyncio.create_task(fetch_crawl4ai(website)) if use_crawl4ai else None

    async def bounded(task, timeout_s: float) -> dict:
        try:
            return await asyncio.wait_for(task, timeout=timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return {"ok": False, "error": type(exc).__name__}

    scrap, c4 = await asyncio.gather(
        bounded(scrap_task, 25 if os.getenv("LEADX_FETCH_ENGINE", "1") == "0" else float(os.getenv("LEADX_FETCH_BUDGET_S", "60")) + 65),
        bounded(crawl_task, 55) if crawl_task else asyncio.sleep(0, result={}),
    )

    html = scrap.get("html") or ""
    text = scrap.get("text") or ""
    md = c4.get("markdown") or ""
    method_parts = []
    if scrap.get("ok"): method_parts.append(scrap.get("method") or "scrapling")
    if c4.get("ok"): method_parts.append("crawl4ai")

    content = "\n".join(x for x in (
        html,
        "" if text == html else text,
        c4.get("html") or "",
        c4.get("text") or "",
        md,
    ) if x)

    parsed = _parse_content(content, website) if content else {}
    if facts := site_facts(html):
        parsed["site"] = facts
    firecrawl_calls = 0
    firecrawl_cost = 0.0
    site_ok = bool(content)
    hints = dict(hints or {})
    hints.setdefault("name", company_name)
    hints.setdefault("city", city)
    hints["website"] = website
    hints["fetch_category"] = scrap.get("category")

    if not content and not _recovery_enabled():
        empty["error"] = scrap.get("error") or c4.get("error") or "all_fetchers_failed"
        empty["acquisition"] = _acq_meta(scrap, "failed")
        return empty

    # Crawl high-value internal pages (contact/about/team/services/locations) so
    # enrichment is domain-deep instead of homepage-only.
    tried: set = set()
    crawl: dict = {}
    secondary_urls: list = []
    secondary_html = ""
    try:
        secondary_html, secondary_urls = (
            await _within_budget(
                _fetch_secondary_pages(website, html or content, tried=tried, stats=crawl, use_firecrawl_for_secondary=use_firecrawl and os.getenv('LEADX_FIRECRAWL_SECONDARY', '0') == '1'),
                need=4.0, default=("", []),
            ) if site_ok else ("", [])
        )
        if secondary_html:
            for _, facts in crawl.get("parsed") or [(website, _parse_content(secondary_html, website))]:
                parsed = _merge_parsed(parsed, facts)
            parsed['secondary_pages'] = secondary_urls
    except Exception as e:
        logger.debug('secondary enrichment crawl failed: %s', e)

    # Contact page follow-up if no email
    if site_ok and not parsed.get("emails"):
        extra = await _within_budget(_try_contact_pages(website, parsed.get("emails") or [], tried), need=4.0, default={}) or {}
        if extra.get("emails"):
            parsed = _merge_parsed(parsed, extra)
            method_parts.append("contact-pages")
            secondary_urls = secondary_urls + [u for u in (extra.get("secondary_pages") or []) if u not in secondary_urls]

    # Public-search waterfall for missing contact/decision-maker fields. Uses only
    # indexed public results and can be disabled to conserve Serper quota.
    # Paid Serper lookup is a fallback: only when the free crawl found no email
    # (owner-only lookups are opt-in via ENRICH_SEARCH_FALLBACK_OWNER=1).
    _os = __import__('os')
    serper_found: dict = {}
    site_emails, site_phones = list(parsed.get("emails") or []), list(parsed.get("phones") or [parsed.get("phone_from_web")])  # what the site itself gave, before any search/recovery merge
    _need_search = (not parsed.get('email')) or (not parsed.get('phone_from_web')) or (_os.getenv('ENRICH_SEARCH_FALLBACK_OWNER', '0') == '1' and not parsed.get('owner_name'))
    if _os.getenv('ENRICH_SEARCH_FALLBACK', '1') == '1' and _os.getenv('LEADX_PAID_FALLBACK', 'auto').strip().lower() != 'never' and _need_search:
        try:
            host = urlparse(website).netloc
            brand = (company_name or '').strip() or host.split('.')[0].replace('-', ' ')
            fallback = await _within_budget(_serper_contact_fallback(brand, city, host), need=5.0, default={}) or {}
            serper_found = fallback
            if fallback.get('phones'):
                parsed['phones'] = list(dict.fromkeys((parsed.get('phones') or []) + fallback['phones']))[:10]
            if fallback.get('emails'):
                parsed['emails'] = list(dict.fromkeys((parsed.get('emails') or []) + fallback['emails']))[:20]
                parsed['email'] = parsed['emails'][0]
                parsed['email_valid'] = is_valid_email(parsed['email'])
            if fallback.get('decision_makers'):
                parsed['decision_makers'] = _join_people(parsed.get('decision_makers'), fallback['decision_makers'])
                if not parsed.get('owner_name'):
                    parsed['owner_name'] = fallback['decision_makers'][0].get('name')
            parsed['social_links'] = {**(parsed.get('social_links') or {}), **(fallback.get('social_links') or {})}
        except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)

    # Alternative-source recovery: the site was unreadable (challenge, 403/429, DNS, timeout, empty) or gave no contact at all.
    # Identity-matched public sources only; nothing is merged unless domain/phone/address and name agree (alt_recovery.identity_match).
    found: dict = {}
    alt: dict = {}
    # Finding one contact type does not stop the search for the other: the free alternative sources keep looking for whichever is missing.
    if _recovery_enabled() and (not site_ok or not (parsed.get("email") and parsed.get("phone_from_web"))):
        try:
            from app.integrations.prod.alt_recovery import recover
            have = {k: parsed.get(v) for k, v in (("email", "email"), ("phone", "phone_from_web")) if parsed.get(v)}
            partial = site_ok and not hints.get("force_alt") and bool(parsed.get("email") or parsed.get("phone_from_web"))
            covered = not hints.get("force_alt") and all(hints.get(f) for f in ("email", "phone") if f not in have)
            listed = partial and covered  # the listing already has what the site lacks: skip the slow archives
            alt = await _within_budget(
                recover(hints, have, want=tuple(f for f in ("email", "phone") if f not in have),
                        sources="hints" if listed else "hints,archive,commoncrawl,directory,search" if partial else (None if not site_ok or hints.get("force_alt") else "hints"),
                        **({"deadline_s": 12} if covered else {})),  # a second source is a bonus here, not worth a long wait
                need=6.0, default={},
            ) or {}
            found = alt.get("found") or {}
            if "email" in found:
                parsed["emails"] = list(dict.fromkeys((parsed.get("emails") or []) + [found["email"]["value"]]))[:20]
                parsed["email"] = parsed["emails"][0]
                parsed["email_valid"] = is_valid_email(parsed["email"])
            if "phone" in found and not parsed.get("phone_from_web"):
                parsed["phone_from_web"] = found["phone"]["value"]
            if "owner_name" in found and not parsed.get("owner_name"):
                parsed["owner_name"] = found["owner_name"]["value"]
            parsed["social_links"] = {**(alt.get("social_links") or {}), **(parsed.get("social_links") or {})}
            real = [f["source"] for f in found.values() if f["source"] != "hints"] if site_ok else [f["source"] for f in found.values()]
            if real:
                method_parts.append("alt:" + "+".join(dict.fromkeys(real)))
        except Exception as exc:
            logger.debug("alt recovery failed: %s", exc)

    from app.integrations.prod import quote_reader
    if site_ok and not parsed.get("owner_name") and quote_reader.enabled():
        read = await _within_budget(quote_reader.find_owner(f"{content or ''} {secondary_html or ''}", company_name or ""), need=6.0, default=None)
        if read:
            parsed["owner_name"] = read["owner_name"]
            method_parts.append("ai-quote")

    # Firecrawl (paid) is the last resort: only after the free crawl, browser/Crawl4AI and index/alternative recovery all left no email or phone,
    # and only for a JS shell or an unrecovered challenge (fetch_engine.firecrawl_last_resort holds every gate, cap and cache).
    contact_missing = not parsed.get("email") and not parsed.get("phone_from_web")
    fc_cat = scrap.get("category") if not site_ok else ("js_shell" if _needs_rendering(content) else None)
    if use_firecrawl and fc_cat:
        try:
            from app.integrations.prod import fetch_engine
            fc = await _within_budget(
                fetch_engine.firecrawl_last_resort(website, fc_cat, recovered=not contact_missing),
                need=8.0, default={"ok": False, "html": "", "markdown": "", "skipped": "time_budget", "cost": 0.0},
            )
            if not fc["skipped"]:
                firecrawl_calls += 1
                firecrawl_cost += fc.get("cost", 0.0)
            fc_content = "\n".join(x for x in (fc.get("html"), fc.get("markdown")) if x)
            if fc_content:
                content = "\n".join(x for x in (content, fc_content) if x)
                parsed = _merge_parsed(parsed, _parse_content(fc_content, website))
                if fc.get("ok"):
                    method_parts.append("firecrawl")
                    md = md or fc.get("markdown") or ""
        except Exception as e:
            logger.debug("firecrawl last resort failed: %s", e)

    # Every email/phone seen, with its source. The primary email/phone fields below keep their existing meaning.
    from app.integrations.prod import contact_candidates as cc
    cc.add_many(parsed, "email", site_emails, "website", 0.8, "verified")
    cc.add_many(parsed, "phone", site_phones, "website", 0.8, "verified")
    for f, kind in (("email", "email"), ("phone", "phone")):
        if f in found:
            cc.add(parsed, kind, found[f]["value"], "alt:" + str(found[f]["source"]), float(found[f].get("confidence") or 0.6),
                   "inferred" if found[f]["source"] == "hints" else "verified", observed_at=found[f].get("observed_at"))
    cc.add_many(parsed, "email", serper_found.get("emails") or [], "serper", 0.5)
    cc.add_many(parsed, "phone", serper_found.get("phones") or [], "serper", 0.5)
    seen_e = {c["value"] for c in parsed.get("email_contacts") or []}  # whatever is left in parsed came from the Firecrawl last resort
    cc.add_many(parsed, "email", [e for e in parsed.get("emails") or [] if cc.norm_value("email", e) not in seen_e], "firecrawl", 0.7, "verified")
    seen_p = {c["value"] for c in parsed.get("phone_contacts") or []}
    cc.add_many(parsed, "phone", [x for x in parsed.get("phones") or [] if cc.norm_value("phone", x) not in seen_p], "firecrawl", 0.7, "verified")
    _dom = urlparse(website).netloc
    if not parsed.get("phone_from_web"):
        # search-snippet phones stay candidates; only site/registry/alt phones become the primary
        parsed["phone_from_web"] = cc.choose_primary({"phone_contacts": [c for c in parsed.get("phone_contacts") or [] if c.get("source") != "serper"]}, "phone")
    if not parsed.get("email"):
        parsed["emails"] = [e for e in [cc.choose_primary(parsed, "email")] if e]
        parsed["email"] = parsed["emails"][0] if parsed["emails"] else None
        parsed["email_valid"] = is_valid_email(parsed["email"]) if parsed["email"] else None
    # discovery hints stay candidates only (never the enrichment's primary); the lead keeps them either way
    cc.add(parsed, "email", hints.get("email"), "hints", 0.4, identity="@" in str(hints.get("email") or "") and _email_belongs(str(hints["email"]).lower(), _dom, company_name or ""))
    cc.add(parsed, "phone", hints.get("phone"), "hints", 0.4)

    # Rank candidate emails so the most reachable, most relevant address is primary.
    try:
        from app.integrations.prod.contact_quality import rank_emails, contact_confidence
        ranked = rank_emails(parsed.get("emails") or ([parsed["email"]] if parsed.get("email") else []),
                             website, parsed.get("owner_name"))
        if ranked:
            if ranked[0] != parsed.get("email"):
                parsed["email"] = ranked[0]
                parsed["email_valid"] = is_valid_email(ranked[0])
            parsed["emails"] = ranked[:20]
        parsed["contact_confidence"] = contact_confidence(
            email=parsed.get("email"), email_valid=parsed.get("email_valid"),
            phone=parsed.get("phone_from_web"), website=website,
            owner_name=parsed.get("owner_name"), has_social=bool(parsed.get("social_links")),
            secondary_pages=len(parsed.get("secondary_pages") or []),
        )
    except Exception as e:  # ranking must never break enrichment
        logger.debug("contact ranking skipped: %s", e)

    ok = bool(
        parsed.get("email")
        or parsed.get("has_booking")
        or parsed.get("services")
        or parsed.get("phone_from_web")
        or parsed.get("social_links")
    )
    from app.integrations.prod import acquisition as acq, content_prep, fetch_telemetry
    profile = content_prep.extract_profile(html or content, parsed) if site_ok else {}
    if hints.get("category") and "industries" not in profile:
        profile["industries"] = {"value": [hints["category"]], "source": "discovery_record"}
    pages_crawled = (1 if site_ok else 0) + len(secondary_urls)   # homepage + secondary pages that returned content
    from app.integrations.prod.buying_signals import hiring_from_html
    hiring = hiring_from_html(content + "\n" + (secondary_html or ""))
    if hiring:
        parsed["hiring"] = hiring
    parsed["crawl"] = {"pages_crawled": pages_crawled, "pages": secondary_urls, "from_sitemap": crawl.get("sitemap_urls", []),
                       "failed": crawl.get("failed", []), "skipped": max(0, crawl.get("skipped", 0))}
    parsed["gaps"] = _gap_reasons(parsed, site_ok, scrap.get("category"), crawl.get("failed", []))
    for m in {f["method"] for f in found.values() if f.get("method")}:
        fetch_telemetry.count("index_recovery_" + m)
    fetch_telemetry.count("pages_crawled", pages_crawled); fetch_telemetry.count("sites_crawled")  # per-site value is in raw_extraction.crawl (fetch_outcomes has no column for it)
    prov = acq.build_provenance(parsed, profile, website if site_ok else None, found, {"email": hints.get("email"), "phone": hints.get("phone")})
    klass = acq.acquisition_class(site_ok, found, {"email": hints.get("email"), "phone": hints.get("phone")})
    ok = ok and klass not in ("hint_only",)  # discovery hints are not an enrichment; the lead keeps them either way
    meta = _acq_meta(scrap, klass)
    meta.update(pages_crawled=pages_crawled, completeness=acq.completeness(prov), recovery={"sources_tried": alt.get("sources_tried", []), "found": sorted(found), "rejected": alt.get("rejected", []), "cost": alt.get("cost", 0.0),
                "index_methods": sorted({f["method"] for f in found.values() if f.get("method")})},   # index recovery is reported apart from fetch success: website_fetched stays false
                tokens=0, llm_candidate=content_prep.needs_llm(parsed, content_prep.main_text(html, 6000)) if site_ok else False,
                cost=round(meta["cost"] + firecrawl_cost + alt.get("cost", 0.0), 4), fields=sorted(f for f, v in prov.items() if v.get("status") != "hint"))
    fetch_telemetry.record_outcome({"domain": urlparse(website).hostname, "website_fetched": site_ok, "category": meta["category"], "challenge": meta["challenge"],
                                    "acquisition": klass, "recovery_sources": meta["recovery"]["found"] and sorted({f["source"] for f in found.values()}), "completeness": meta["completeness"],
                                    "fields": meta["fields"], "elapsed_ms": meta["elapsed_ms"], "cost": meta["cost"], "tokens": 0, "provider": meta["provider"],
                                    "needs_human": bool(meta["challenge"]), "human_status": "pending" if meta["challenge"] else None, "http_status": meta["status"]})
    return {
        "website": website,
        "email": parsed.get("email"),
        "email_valid": parsed.get("email_valid"),
        "emails": parsed.get("emails") or [],
        "phone_from_web": parsed.get("phone_from_web"),
        "email_contacts": parsed.get("email_contacts") or [],
        "phone_contacts": parsed.get("phone_contacts") or [],
        "has_booking": parsed.get("has_booking") or False,
        "booking_platform": parsed.get("booking_platform"),
        "services": (profile.get("services") or {}).get("value") or parsed.get("services") or [],
        "social_links": parsed.get("social_links") or {},
        "owner_name": parsed.get("owner_name"),
        "decision_makers": _decision_makers(parsed),
        "markdown_summary": (md or "")[:4000] or None,
        "skipped_steps": skipped,
        "raw_extraction": {**parsed, "skipped_steps": skipped, "field_provenance": prov, "profile": profile, "acquisition": {k: v for k, v in meta.items() if k != "attempts"}},  # persisted in enrichment.raw_extraction
        "profile": profile,
        "field_provenance": prov,
        "acquisition": meta,
        "enrichment_method": "+".join(dict.fromkeys(method_parts)) or "unknown",
        "enrichment_ok": ok,
        "firecrawl_calls": firecrawl_calls,
        "pages_crawled": pages_crawled,
        "error": None if ok else (f"site_challenge:{meta['challenge']}" if meta["challenge"] else scrap.get("error") if not site_ok else "sparse_extraction"),
    }


def _recovery_enabled() -> bool:
    return os.getenv("LEADX_ALT_RECOVERY", "1") != "0" and os.getenv("LEADX_FETCH_ENGINE", "1") != "0"


def _acq_meta(scrap: dict, klass: str) -> dict:
    return {"class": klass, "website_fetched": bool(scrap.get("ok")), "category": scrap.get("category"), "challenge": scrap.get("challenge"), "status": scrap.get("status"),
            "provider": scrap.get("method"), "attempts": scrap.get("attempts") or [], "elapsed_ms": scrap.get("elapsed_ms") or 0, "cost": float(scrap.get("cost") or 0.0),
            "cooldown": bool(scrap.get("cooldown")), "cached": bool(scrap.get("cached"))}


async def _resolve_website(name: str, city: Optional[str] = None) -> Optional[str]:
    """Find official website for a business name via Serper (social-origin leads)."""
    if not name or len(name) < 2:
        return None
    if __import__("os").getenv("LEADX_PAID_FALLBACK", "auto").strip().lower() == "never":
        return None
    q = f"{name} official website"
    if city:
        q = f"{name} {city} official website"
    try:
        from app.integrations.prod.key_pool import with_key_rotation
        import httpx

        async def _call(api_key: str):
            async with egress.client(timeout=15) as client:
                r = await client.post(
                    "https://google.serper.dev/search",
                    headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                    json={"q": q, "num": 5},
                )
                r.raise_for_status()
                return (r.json() or {}).get("organic") or []

        results = await with_key_rotation("serper", _call)
    except Exception:
        return None
    skip = ("linkedin.com", "instagram.com", "facebook.com", "yelp.com", "yellowpages", "wikipedia")
    for item in results or []:
        link = item.get("link") or ""
        if not link.startswith("http"):
            continue
        if any(s in link.lower() for s in skip):
            continue
        return link.split("?")[0]
    return None


async def enrich_batch(
    leads: list[dict],
    max_concurrent: int = 6,
    use_crawl4ai: bool = True,
    use_firecrawl: bool = True,
) -> list[dict]:
    sem = asyncio.Semaphore(max_concurrent)

    async def _one(lead: dict) -> dict:
        url = lead.get("website")
        # Social-discovered leads often lack website — resolve via Serper
        if not url and lead.get("name"):
            try:
                url = await _resolve_website(lead.get("name"), lead.get("city"))
                if url:
                    lead["website"] = url
                    lead["website_domain"] = extract_domain(url)
            except Exception as exc: __import__("logging").getLogger(__name__).debug("suppressed optional failure: %s", exc)
        if not url:
            # Still mark partial OK if we already have LinkedIn/IG decision maker
            if lead.get("linkedin_url") or lead.get("instagram_handle") or lead.get("owner_name"):
                lead["enrichment_ok"] = True
                lead["enrichment_method"] = lead.get("source") or "social_only"
            else:
                lead["enrichment_ok"] = False
            return lead
        async with sem:
            try:
                info = await enrich_one(url, use_crawl4ai=use_crawl4ai, use_firecrawl=use_firecrawl, company_name=lead.get("name") or lead.get("company_name"), city=lead.get("city"),
                                        hints={"phone": lead.get("phone_e164") or lead.get("phone"), "email": lead.get("email"), "address": lead.get("address"), "category": lead.get("category"),
                                               "social_links": lead.get("social_links") or {}, "region": lead.get("region") or lead.get("state")})
            except Exception as e:
                logger.exception("enrich_one crashed for %s", url)
                lead["enrichment_ok"] = False
                lead["enrichment_error"] = str(e)
                return lead

            lead["acquisition"] = info.get("acquisition")
            if (info.get("acquisition") or {}).get("challenge"):
                lead["fetch_challenge"] = info["acquisition"]["challenge"]
            if info.get("enrichment_ok"):
                lead["field_provenance"] = info.get("field_provenance")
                lead["profile"] = info.get("profile")
                lead["email"] = info.get("email") or lead.get("email")
                lead["email_valid"] = info.get("email_valid")
                lead["emails"] = info.get("emails") or []
                from app.integrations.prod import contact_candidates as cc
                cc.merge(lead, info)
                if info.get("phone_from_web") and not lead.get("phone_normalized"):
                    lead["phone"] = info["phone_from_web"]
                    lead["phone_normalized"] = normalize_phone(info["phone_from_web"])
                lead["has_booking"] = info.get("has_booking", False)
                lead["booking_platform"] = info.get("booking_platform")
                lead["services"] = info.get("services") or []
                lead["social_links"] = info.get("social_links") or {}
                lead["social_urls"] = info.get("social_urls") or {}
                lead["owner_name"] = info.get("owner_name") or lead.get("owner_name")
                lead["decision_makers"] = info.get("decision_makers") or lead.get("decision_makers") or []
                lead["markdown_summary"] = info.get("markdown_summary")
                lead["enrichment_method"] = info.get("enrichment_method")
                lead["enrichment_ok"] = True
                lead["raw_extraction"] = info.get("raw_extraction") or {}
            else:
                lead["enrichment_ok"] = False
                lead["enrichment_error"] = info.get("error")
            return lead

    results = await asyncio.gather(*[_one(l) for l in leads], return_exceptions=False)
    ok_n = sum(1 for l in results if l.get("enrichment_ok"))
    logger.info("enrich_batch done: %s/%s ok", ok_n, len(results))
    return results
