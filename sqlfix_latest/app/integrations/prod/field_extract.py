"""Typed, evidence-carrying field extraction from a fetched page (HTML or markdown).

Each field has its own extractor and validator and records HOW it was found, so a value can never land in the wrong field
(for example a TikTok URL or an `@2x.png` filename in `email`). Order of trust: structured data (JSON-LD, mailto:, tel:,
Cloudflare-encoded) before visible text. Pure functions, no I/O, no provider calls."""
from __future__ import annotations

import html as _html
import functools
import json
import re
from difflib import SequenceMatcher
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlparse

from app.integrations.prod.utils import PHONE_EXTRACT_RE, is_valid_email, normalize_phone, to_e164

SOCIAL_HOSTS = {
    "instagram": ("instagram.com",), "facebook": ("facebook.com", "fb.com", "fb.me"), "linkedin": ("linkedin.com",),
    "tiktok": ("tiktok.com",), "youtube": ("youtube.com", "youtu.be"), "x": ("x.com", "twitter.com"), "pinterest": ("pinterest.com",),
    "telegram": ("t.me", "telegram.me"), "whatsapp": ("wa.me", "api.whatsapp.com", "whatsapp.com"),
}
LINK_HUBS = ("linktr.ee", "beacons.ai", "bio.link", "lnk.bio", "campsite.bio", "taplink.cc", "linkin.bio", "solo.to", "carrd.co")
_ALL_SOCIAL_HOSTS = tuple(h for hs in SOCIAL_HOSTS.values() for h in hs)
# handles / paths that are platform furniture (share buttons, embeds, "powered by"), never the business's own profile
_NOT_PROFILE = {
    "instagram": {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv", "about", "legal", "developer", "web"},
    "facebook": {"sharer", "sharer.php", "share", "share.php", "dialog", "plugins", "tr", "events", "watch", "policies", "login", "help", "groups", "pages", "marketplace", "business", "ads", "privacy", "l.php", "photo", "photo.php", "permalink.php", "story.php", "hashtag"},
    "linkedin": {"shareArticle", "sharing", "feed", "jobs", "learning", "pulse", "legal", "help", "authwall", "login", "signup", "posts"},
    "tiktok": {"embed", "discover", "tag", "video", "foryou", "login", "about", "legal"},
    "youtube": {"watch", "embed", "playlist", "results", "feed", "shorts", "live", "redirect", "about", "t"},
    "x": {"share", "intent", "home", "i", "search", "hashtag", "login", "tos", "privacy", "widgets.js", "settings", "explore"},
    "pinterest": {"pin", "pin.it", "search", "ideas", "login", "about"},
    "telegram": {"share", "joinchat"},
}
_PLATFORM_HANDLES = {"facebook", "instagram", "wix", "wixsite", "squarespace", "godaddy", "shopify", "wordpress", "twitter", "x", "tiktok", "youtube", "linkedin", "google", "whatsapp", "pinterest", "telegram", "weebly", "sharer", "tr"}

_BAD_EMAIL_DOMAINS = {"sentry.io", "sentry-next.wixpress.com", "wixpress.com", "wix.com", "example.com", "example.org", "domain.com", "yourdomain.com", "email.com", "test.com", "mysite.com", "yoursite.com",
                      "schema.org", "w3.org", "squarespace.com", "shopify.com", "godaddy.com", "wordpress.com", "weebly.com", "cloudflare.com", "googleapis.com", "gstatic.com",
                      "gravatar.com", "cloudfront.net", "amazonaws.com", "mailchimp.com", "sendgrid.net", "hubspot.com", "intercom.io"} | set(_ALL_SOCIAL_HOSTS)
_FREE_MAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com", "icloud.com", "proton.me", "protonmail.com", "live.com", "msn.com", "me.com", "gmx.com", "yahoo.co.uk", "hotmail.co.uk"}
# Booking pages carry the platform's own contacts and its customers' testimonials.
_BOOKING_HOSTS = {"joinblvd.com", "vagaro.com", "booksy.com", "fresha.com", "mindbodyonline.com", "setmore.com", "acuityscheduling.com", "glossgenius.com"}
_NOREPLY = re.compile(r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|bounce|unsubscribe|abuse|postmaster|webmaster|wordpress|root|admin@wix)", re.I)
# form placeholders ("youremail@gmail.com"). The second set can be a real mailbox, but only on the company's own domain.
_TEMPLATE_LOCAL = re.compile(r"^(your[-_.]?(e?mail|name|address)|(first|f)[-_.]?(name)?[-_.]?last(name)?|j[-_.]?doe|(john|jane)[-_.]?doe|someone|example)$", re.I)
_TEMPLATE_UNLESS_OWN = {"name", "email", "user", "username", "test", "me", "you"}
_ROLE = re.compile(r"^(info|contact|hello|hi|office|admin|sales|support|team|help|enquiries|inquiries|appointments|booking|bookings|reception|frontdesk|service|mail|care|general|orders|billing|accounts|marketing|press|hr|jobs|careers)$", re.I)
_EMAIL_IN_TEXT = re.compile(r"(?<![\w.+%/@-])([A-Za-z0-9._%+\-]{1,64})@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,24})(?![\w@-])")
_FILE_EXT = {"png", "jpg", "jpeg", "gif", "webp", "svg", "ico", "css", "js", "woff", "woff2", "ttf", "map", "pdf", "mp4", "avif"}


class _Page(HTMLParser):
    """One pass over the document: anchors, ld+json blocks, meta tags, visible text. Tolerant of broken HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, str, dict]] = []   # (href, text, attrs)
        self.ldjson: list[str] = []
        self.meta: dict[str, str] = {}
        self.cfemail: list[str] = []
        self.text: list[str] = []
        self.title = ""
        self._stack: list[str] = []
        self._a: dict | None = None
        self._ld = False
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        self._stack.append(tag)
        if tag in ("script", "style", "noscript", "svg", "template"):
            if tag == "script" and "ld+json" in a.get("type", "").lower():
                self._ld = True; self.ldjson.append("")
            else:
                self._skip += 1
        if tag == "a" and a.get("href"):
            self._a = {"href": a["href"], "attrs": a, "text": ""}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"])
        if "data-cfemail" in a:
            self.cfemail.append(a["data-cfemail"])
        if a.get("href", "").startswith("/cdn-cgi/l/email-protection#"):
            self.cfemail.append(a["href"].split("#", 1)[1])

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "template"):
            if self._ld and tag == "script":
                self._ld = False
            elif self._skip:
                self._skip -= 1
        if tag == "a" and self._a is not None:
            self.anchors.append((self._a["href"], self._a["text"].strip(), self._a["attrs"])); self._a = None
        if self._stack:
            self._stack.pop()

    def handle_data(self, data):
        if self._ld and self.ldjson:
            self.ldjson[-1] += data
            return
        if self._skip:
            return
        if self._stack and self._stack[-1] == "title" and not self.title:
            self.title = data.strip()
        self.text.append(data)
        if self._a is not None:
            self._a["text"] += data


def _cf_decode(hexstr: str) -> str | None:
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except Exception:
        return None


@functools.lru_cache(maxsize=8192)
def _host(url: str) -> str:
    try:
        return (urlparse(url if "//" in url else "//" + url).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _site_domain(site: str) -> str:
    return _host(site) if site else ""


def classify_social(url: str) -> dict | None:
    """Return {platform, handle, url, kind} for a profile-like URL; None for share buttons, posts, embeds and platform furniture."""
    try:
        u = urlparse(url.strip())
    except Exception:
        return None
    host = (u.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    parts = [p for p in unquote(u.path).split("/") if p]
    for platform, hosts in SOCIAL_HOSTS.items():
        if host not in hosts and not any(host.endswith("." + h) for h in hosts):
            continue
        if platform == "whatsapp":
            digits = re.sub(r"\D", "", (parts[0] if host == "wa.me" and parts else (parse_qs(u.query).get("phone") or [""])[0]))
            return {"platform": "whatsapp", "handle": digits, "url": f"https://wa.me/{digits}", "kind": "phone"} if 8 <= len(digits) <= 15 else None
        if platform == "linkedin":
            if len(parts) >= 2 and parts[0] in ("company", "in", "school", "showcase"):
                slug = parts[1]
                return {"platform": "linkedin", "handle": slug, "url": f"https://www.linkedin.com/{parts[0]}/{slug}", "kind": "company" if parts[0] != "in" else "person"}
            return None
        if platform == "youtube":
            if parts and parts[0].startswith("@"):
                return {"platform": "youtube", "handle": parts[0], "url": f"https://www.youtube.com/{parts[0]}", "kind": "channel"}
            if len(parts) >= 2 and parts[0] in ("channel", "c", "user"):
                return {"platform": "youtube", "handle": parts[1], "url": f"https://www.youtube.com/{parts[0]}/{parts[1]}", "kind": "channel"}
            return None
        if platform == "tiktok":
            if parts and re.fullmatch(r"@[A-Za-z0-9._]{2,24}", parts[0]):
                return {"platform": "tiktok", "handle": parts[0].lstrip("@"), "url": f"https://www.tiktok.com/{parts[0]}", "kind": "profile"}
            return None
        if platform == "facebook":
            if parts and parts[0] == "profile.php" and parse_qs(u.query).get("id"):
                fid = parse_qs(u.query)["id"][0]
                return {"platform": "facebook", "handle": fid, "url": f"https://www.facebook.com/profile.php?id={fid}", "kind": "profile"}
            if parts and parts[0].lower() not in _NOT_PROFILE["facebook"] and parts[0].lower() not in _PLATFORM_HANDLES and re.fullmatch(r"[A-Za-z0-9.\-]{3,80}", parts[0]):
                return {"platform": "facebook", "handle": parts[0], "url": f"https://www.facebook.com/{parts[0]}", "kind": "page"}
            return None
        if not parts:
            return None
        first = parts[0].lstrip("@")
        if first.lower() in {x.lower() for x in _NOT_PROFILE.get(platform, set())} or first.lower() in _PLATFORM_HANDLES:
            return None
        if platform == "instagram" and not re.fullmatch(r"[A-Za-z0-9._]{1,30}", first):
            return None
        if platform in ("x", "pinterest", "telegram") and not re.fullmatch(r"[A-Za-z0-9_.\-]{2,60}", first):
            return None
        base = {"instagram": "https://www.instagram.com/{h}/", "x": "https://x.com/{h}", "pinterest": "https://www.pinterest.com/{h}/", "telegram": "https://t.me/{h}"}[platform]
        return {"platform": platform, "handle": first, "url": base.format(h=first), "kind": "profile"}
    return None


def _email_ok(addr: str, site_domain: str) -> tuple[bool, str, float]:
    """(accepted, reason_or_kind, confidence_factor)"""
    a = addr.strip().strip(".,;:<>()[]\"'").lower()
    if not is_valid_email(a):
        return False, "invalid_format", 0
    local, domain = a.rsplit("@", 1)
    if domain.rsplit(".", 1)[-1] in _FILE_EXT or re.search(r"@\d?x\b|@[23]x\.", a):
        return False, "image_filename", 0
    tld = domain.rsplit(".", 1)[-1]
    if len(tld) > 2 and tld not in _GTLDS:
        return False, "unknown_tld", 0
    if domain in _BAD_EMAIL_DOMAINS or any(domain.endswith("." + d) for d in _BAD_EMAIL_DOMAINS):
        return False, "platform_or_placeholder_domain", 0
    if _NOREPLY.match(local):
        return False, "no_reply_address", 0
    if len(local) > 40 or re.fullmatch(r"[0-9a-f]{24,}", local):
        return False, "machine_generated_local_part", 0
    same = bool(site_domain) and (domain == site_domain or domain.endswith("." + site_domain) or site_domain.endswith("." + domain))
    if _TEMPLATE_LOCAL.match(local) or (local in _TEMPLATE_UNLESS_OWN and not same):
        return False, "placeholder_address", 0
    if same:
        return True, "business_domain", 1.0
    if domain in _FREE_MAIL:
        return True, "free_mail", 0.85
    return True, "third_party_domain", 0.5


def _walk_ld(node: Any) -> Iterable[dict]:
    if isinstance(node, list):
        for x in node:
            yield from _walk_ld(x)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "mainEntity", "mainEntityOfPage", "itemListElement", "member", "employee", "founder", "department", "subOrganization"):
            if key in node:
                yield from _walk_ld(node[key])


_BIZ_TYPES = re.compile(r"(LocalBusiness|Organization|Dentist|Physician|MedicalBusiness|MedicalClinic|HealthAndBeautyBusiness|BeautySalon|HairSalon|DaySpa|HealthClub|SportsActivityLocation|"
                        r"Store|Restaurant|ProfessionalService|LegalService|Attorney|AccountingService|RealEstateAgent|AutoRepair|Plumber|Electrician|HVACBusiness|RoofingContractor|"
                        r"HomeAndConstructionBusiness|FinancialService|TravelAgency|EntertainmentBusiness|FoodEstablishment|LodgingBusiness|Hotel|School|Corporation|NGO)", re.I)


def _as_list(v: Any) -> list:
    return v if isinstance(v, list) else ([] if v in (None, "") else [v])


def _jsonld_business(blocks: list[str]) -> dict:
    out: dict[str, Any] = {}
    people: list[dict] = []
    for raw in blocks:
        try:
            data = json.loads(raw.strip().rstrip(";"))
        except Exception:
            try:
                data = json.loads(re.sub(r",\s*([}\]])", r"\1", raw.strip()))
            except Exception:
                continue
        for node in _walk_ld(data):
            types = " ".join(str(t) for t in _as_list(node.get("@type")))
            if re.search(r"Person", types) and node.get("name") and is_plausible_person(str(node["name"])):
                people.append({"name": str(node["name"]).strip(), "title": str(node.get("jobTitle") or "").strip() or None, "source": "jsonld",
                               **({"email": str(node["email"]).removeprefix("mailto:").strip().lower()} if is_valid_email(str(node.get("email") or "").removeprefix("mailto:")) else {})})
            if not _BIZ_TYPES.search(types):
                continue
            out.setdefault("type", types.split()[0])
            if node.get("numberOfEmployees") and "numberOfEmployees" not in out:
                out["numberOfEmployees"] = node["numberOfEmployees"]
            for src, dst in (("name", "name"), ("telephone", "telephone"), ("email", "email"), ("url", "url"), ("description", "description"), ("priceRange", "price_range")):
                if node.get(src) and dst not in out:
                    out[dst] = str(node[src]).strip()
            addr = node.get("address")
            if isinstance(addr, dict) and "address" not in out:
                out["address"] = {k: str(addr.get(k) or "").strip() for k in ("streetAddress", "addressLocality", "addressRegion", "postalCode", "addressCountry") if addr.get(k)}
            elif isinstance(addr, str) and "address" not in out:
                out["address"] = {"streetAddress": addr}
            rating = node.get("aggregateRating")
            if isinstance(rating, dict) and "rating" not in out:
                try:
                    out["rating"] = {"value": float(rating.get("ratingValue")), "count": int(float(rating.get("reviewCount") or rating.get("ratingCount") or 0))}
                except (TypeError, ValueError):
                    pass
            geo = node.get("geo")
            if isinstance(geo, dict) and "geo" not in out:
                try:
                    out["geo"] = {"lat": float(geo.get("latitude")), "lon": float(geo.get("longitude"))}
                except (TypeError, ValueError):
                    pass
            hours = node.get("openingHours") or node.get("openingHoursSpecification")
            if hours and "hours" not in out:
                out["hours"] = hours
            same = [str(x) for x in _as_list(node.get("sameAs")) if x]
            if same:
                out.setdefault("same_as", [])
                out["same_as"] += [x for x in same if x not in out["same_as"]]
            for key in ("founder", "employee", "member"):
                for p in _as_list(node.get(key)):
                    if isinstance(p, dict) and p.get("name") and is_plausible_person(str(p["name"])):
                        people.append({"name": str(p["name"]).strip(), "title": str(p.get("jobTitle") or ("Founder" if key == "founder" else "")).strip() or None, "source": "jsonld"})
    if people:
        out["people"] = [dict(t) for t in {tuple(sorted(p.items())) for p in people}][:12]
    return out


_US_ADDR = re.compile(r"\b(\d{1,6}\s+[A-Za-z0-9.\- ]{3,40}?\s(?:St|Street|Ave|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Ln|Lane|Way|Ct|Court|Pkwy|Parkway|Hwy|Highway|Pl|Place|Sq|Suite|Ste)\b\.?(?:\s*(?:#|Suite|Ste\.?|Unit)\s*[\w\-]+)?)[,\s]+([A-Za-z.\- ]{2,30}),?\s+([A-Z]{2})\s+(\d{5})(?:-\d{4})?\b")
_TITLE = r"(Owner|Founder|Co-?Founder|CEO|President|Principal|Managing (?:Partner|Director)|Practice Manager|Office Manager|General Manager|Director|Dentist|Doctor|Physician)\b"
_PERSON = re.compile(rf"\b((?:Dr\.?\s+)?[A-Z][a-z]+(?:\s+[A-Z]\.)?\s+[A-Z][a-z]+(?:-[A-Z][a-z]+)?)(?:,\s*(?:DDS|DMD|MD|DO|DC|DPT|PhD|Esq|CPA))?\s*[,\-–—|:]\s*{_TITLE}", re.U)


# words that make a "First Last, Title" regex hit a service or business name ("Pediatric Dentistry, Dentist"), not a person
_NOT_A_NAME = {"dentistry", "dental", "dentist", "pediatric", "family", "plumbing", "services", "service", "care", "center", "centre", "clinic", "health", "implant", "implants", "cosmetic",
               "general", "emergency", "orthodontics", "orthodontic", "periodontal", "restorative", "preventive", "pain", "heating", "cooling", "roofing", "repair", "law", "legal", "office",
               "practice", "team", "staff", "welcome", "appointment", "request", "schedule", "contact", "learn", "read", "more", "our", "meet", "your", "sedation", "treatment", "treatments"}
_CALLING = {"US": "1", "CA": "1", "GB": "44", "UK": "44", "AU": "61", "NZ": "64", "IN": "91", "FR": "33", "DE": "49", "JP": "81", "CN": "86"}
_GTLDS = {"com", "net", "org", "edu", "gov", "mil", "int", "info", "biz", "io", "co", "ai", "app", "dev", "xyz", "online", "site", "store", "shop", "tech", "health", "clinic", "dental", "care", "fitness", "salon", "spa", "studio", "media", "agency", "services", "solutions", "group", "law", "legal", "realty", "pro", "club", "life", "world", "today", "design", "marketing", "digital", "cloud", "ink", "cafe", "restaurant", "pizza", "pet", "vet", "tax", "cpa", "plus", "zone", "page", "email", "global", "company", "center", "team", "church", "academy", "bio", "me", "tv", "us", "mobi", "name", "travel", "work", "network", "systems", "institute", "foundation", "directory", "nyc", "plumbing", "construction", "build", "contractors", "repair", "energy"}



# --- people from running text -------------------------------------------------------------------------------------------------
# Small-business sites rarely publish structured data. "Founded by Dr. Sarah Lee", "owned and operated by Mike and Dana Cole",
# "Meet Dr. James Ortiz" and "Sarah Lee, DDS - Owner" name the decision maker in prose; only JSON-LD was read before, so owner_name
# came back empty for nearly every lead. Patterns are deliberately narrow and names strictly validated: a wrong owner name in a
# personalised email is worse than none.
_UP, _LOW = "A-ZÀ-ÖØ-ÞŁŚŻŽŠČ", "a-zß-öø-ÿāăąćčďđēęěğīįıłńňőœřśşšťūůűųźżž"
_NAME_WORD = rf"(?:Mc|Mac|De|Di|O['’]|D['’])?[{_UP}][{_LOW}]+(?:[-'’][{_UP}][{_LOW}]+)?"
_NAME = rf"(?:(?:Dr|Mr|Mrs|Ms)\.?\s+)?{_NAME_WORD}(?:\s+[A-Z]\.)?(?:\s+{_NAME_WORD}){{0,2}}(?![\w'’])"
_NOT_NAME = {
    "with", "university", "school", "chiropractic", "award-winning", "you", "did", "programme", "properties", "vendor",
    "pay", "online", "national", "reputation", "individual",
    "family", "dental", "dentistry", "care", "services", "service", "group", "team", "staff", "company", "inc", "llc", "ltd", "corp",
    "center", "centre", "clinic", "heating", "cooling", "plumbing", "roofing", "air", "home", "homes", "the", "our", "your", "about",
    "contact", "welcome", "meet", "texas", "austin", "nashville", "memphis", "tennessee", "north", "south", "east", "west", "american",
    "associates", "partners", "solutions", "systems", "design", "painting", "landscaping", "cleaning", "repair", "construction",
    "trusts", "trust", "why", "choose", "best", "top", "quality", "expert", "experts", "professional", "certified", "licensed", "local",
    "free", "call", "get", "book", "schedule", "request", "view", "read", "learn", "more", "now", "today", "commercial", "residential",
    "arbor", "tree", "lawn", "garden", "pest", "pool", "electric", "electrical", "mechanical", "contractors", "contractor", "builders",
    "co", "county", "city", "las", "los", "san", "santa", "saint", "st", "fort", "new", "lake", "mount", "vegas", "angeles", "beach", "springs", "valley",
    "finance", "financial", "review", "transactions", "institutions", "retailers", "counsel", "contract",
    "united", "healthcare", "special", "needs", "forms", "who", "what", "we", "are", "see", "by", "other", "open", "creative", "experienced", "experience", "membership",
    "plans", "living", "will", "positions", "questions", "dentist", "dentists", "doctor", "doctors", "partner", "dr", "hill", "country", "smile", "smiles", "credit", "retail",
    "personal", "injury", "injuries", "accident", "accidents", "criminal", "defense", "divorce", "estate", "planning", "wrongful", "death", "malpractice", "medical",
    "truck", "car", "auto", "law", "legal", "practice", "practices", "areas", "implants", "veneers", "whitening", "cosmetic", "emergency", "general", "service", "case",
    "results", "reviews", "gallery", "blog", "news", "careers", "financing", "insurance", "privacy", "policy", "terms", "patient", "patients", "client", "clients",
    "heights", "firm", "attorneys", "attorney", "lawyers", "lawyer", "office", "studio", "salon", "restaurant", "agency", "management", "insurance", "realty",
    "chief", "executive", "officer", "president", "comprehensive", "select", "one", "help", "orthodontist", "know", "button", "magazine", "land", "chapel", "meadows", "happy", "people", "elect", "liability", "environmental", "day", "spa",
    "leave", "key", "phrases", "community", "outreach", "send", "enquiry", "supplier", "portal", "exotic", "aquarium", "world", "location", "plus",
    "contractual", "arrangements", "video", "campus", "enhancement", "projects", "frequently", "asked",
    "give", "kids", "crooked", "teeth", "fear", "missing", "vice", "shareholder", "treasurer", "secretary",
    "memphis", "knoxville", "raleigh", "durham", "charlotte", "greensboro", "chattanooga", "houston", "dallas", "atlanta", "florida",
}
_PLACE_TAIL = {"magazine", "chapel", "city", "county", "springs", "beach", "valley", "lake", "park", "heights", "hill", "land", "meadows"}
_OWNER_PATTERNS = (
    (re.compile(rf"\b(?i:founded|started|established|opened|created)\s+by\s+({_NAME})(?:\s+(?:and|&)\s+({_NAME}))?"), "Founder"),
    (re.compile(rf"\b(?i:owned|operated|run|led|headed|managed)(?:\s+and\s+(?:owned|operated|run|managed))?\s+by\s+({_NAME})(?:\s+(?:and|&)\s+({_NAME}))?"), "Owner"),
    (re.compile(rf"\bMeet\s+Dr\.?\s+({_NAME})"), "Doctor"),
    (re.compile(rf"\bMeet\s+(?:Dr\.?\s+|Mr\.?\s+|Mrs\.?\s+|Ms\.?\s+)?({_NAME})"), None),
    # Credential suffix only after a comma ("Sarah Lee, DDS"): a bare "Name MD" is usually the business name ("Memphis Trusts Arbor MD").
    (re.compile(rf"\b({_NAME}),\s+(?:DDS|DMD|DVM|M\.D\.|MD|DO)\b"), "medical"),
    (re.compile(rf"\b({_NAME}),\s+(?:PE|CPA|Esq\.?)\b"), None),
    (re.compile(rf"\b({_NAME})\s*(?:[,–—|:]|\s-\s)\s*(Owner|Founder|Co-Founder|President|Principal|CEO|General Manager)\b"), "title"),
    (re.compile(rf"\b(Owner|Founder|President|Principal|CEO)(?:\s*[:–—|]|\s+-)\s*({_NAME})\b"), "title_first"),
)


def _clean_person(name: str, page: str = "") -> str | None:
    name = re.sub(r"^(?:Dr|Mr|Mrs|Ms)\.?\s+", "", (name or "").strip())
    name = re.sub(r"\s+", " ", name).strip(" ,.-")
    parts = name.split(" ")
    # "Dr. John Smith Today": drop sentence words around a full name. A trailing place word ("Heddaya Wesley Chapel") spoils all of it.
    if parts[-1].lower() not in _PLACE_TAIL:
        while len(parts) > 2 and parts[-1].lower().strip(".,") in _NOT_NAME:
            parts.pop()
        while len(parts) > 2 and parts[0].lower().strip(".,") in _NOT_NAME:
            parts.pop(0)
    # A "surname" the same page also writes in lower case is usually a word that ran into the name: "Patel Tour", "Us Melissa Perschke".
    # A degree after the full name proves a real one ("Jane White, DDS" on a page about white teeth).
    if page and not re.search(rf"{re.escape(name)},\s*(?:DDS|DMD|DVM|MD|DO|DC|DPT|PhD|Esq|CPA|PE)\b", page):
        prose = lambda w: re.search(rf"(?<![\w@./-]){re.escape(w.lower())}(?![\w@/-]|\.\w)", page) is not None
        while len(parts) > 2 and prose(parts[0]):
            parts.pop(0)
        while len(parts) > 2 and prose(parts[-1]):
            parts.pop()
        if prose(parts[0]) or prose(parts[-1]):
            return None
    name = " ".join(parts)
    if not 2 <= len([x for x in parts if not re.fullmatch(r"[A-Z]\.", x)]) <= 3:
        # "Dr. Ortiz" alone is a surname without a first name: not enough to personalise on.
        return None
    # "Corrin Hatala President-Elect": a job title glued to the name. Real hyphenated surnames carry none of these.
    if any(x.lower().strip(".,") in _NOT_NAME or {"president", "elect", "founder"} & set(x.lower().split("-")) for x in parts):
        return None
    if not all(re.fullmatch(rf"{_NAME_WORD}|[A-Z]\.", x) for x in parts):
        return None
    return name



_CMS_AUTHORS = {"admin", "administrator", "webmaster", "editor", "author", "user", "root", "staff", "support", "info", "sales", "marketing",
                "team", "office", "owner", "manager", "website", "wordpress", "wpadmin", "site", "guest", "customer", "service", "contact"}


def is_plausible_person(name: str) -> bool:
    """A real person's name, not a CMS author handle. WordPress/Yoast JSON-LD publishes the page author as Person "admin", and that
    was being delivered as the lead's owner (outreach "Hi admin,"). Needs at least two alphabetic words, none a known handle."""
    parts = [x for x in re.split(r"[\s]+", (name or "").strip()) if x]
    words = [x.strip(".,") for x in parts]
    if len([w for w in words if re.fullmatch(r"[A-Za-z][A-Za-z'’\-]+", w) and len(w) > 1]) < 2:
        return False
    if any(w.lower() in _CMS_AUTHORS or w.lower() in _NOT_NAME for w in words):
        return False
    return not re.search(r"\d|@|https?:|\.com\b", name or "")


def _other_company(after: str, site: str) -> bool:
    """"Founder of MixAula" under a customer quote is the founder of another company. "CEO of Acme" on acme.com is ours."""
    label = re.sub(r"[^a-z0-9]", "", (site or "").rsplit(".", 1)[0])
    web = re.match(r"\s*[|,–—-]\s*(?:www\.)?([\w-]+)\.(?:com|net|org|io|co)\b", after or "", re.I)  # "Erica Lugo, Owner | EricaFitLove.com"
    if web and re.sub(r"[^a-z0-9]", "", web.group(1).lower()) not in label:
        return True
    m = re.match(r"\s*(?:of|at)\b\s*(?:the\s+)?(.{0,60})", after or "")
    if not m:
        return False
    org = re.match(rf"(?:[{_UP}][\w'’&.-]*\s*)+", m.group(1))
    return bool(org or not m.group(1).strip()) and not any(w in label for w in re.findall(r"[a-z0-9]{4,}", (org.group(0) if org else "").lower()))


def _quoted_from_elsewhere(title: str, site: str) -> bool:
    """A customer quoted on the page: after the job, the title names an organisation that is not this site's.
    "Founder, Kitchenware Brand" or "Partner at Sackers"; "Director, India" and "Owner, Head Chef" stay."""
    label = re.sub(r"[^a-z0-9]", "", (site or "").rsplit(".", 1)[0].lower())
    for joint, rest in re.findall(r"(,|\bat\b)[ \t]*([^,\n]+)", title):
        run = re.match(rf"(?:(?:[{_UP}][\w'’.-]*|&)[ \t]*)+", rest)
        org = [w for w in (run.group(0).split() if run else []) if w != "&"]
        if len(org) < (2 if joint == "," else 1) or re.search(rf"(?i)\b(?:{_CARD_JOB}|officer|chair\w*)\b", " ".join(org)):
            continue
        if not any(w in label for w in re.findall(r"[a-z0-9]{4,}", " ".join(org).lower())):
            return True
    return False


def _long_gone(person: dict, text: str) -> bool:
    """A founder named beside a year before 1950 is the firm's history, not someone to write to."""
    if not re.search(r"(?i)found", str(person.get("title") or "")):
        return False
    spots = [m.start() for m in re.finditer(re.escape(person["name"]), text)]
    return any(re.search(r"\b(?:1[78]\d\d|19[0-4]\d)\b(?![-.]\d)", text[max(0, i - 120):i + 160]) for i in spots)


def people_from_text(text: str, site: str = "") -> list[dict]:
    """Decision makers named in prose. Conservative by design; every hit carries source='text' so it can be ranked below JSON-LD."""
    found: list[dict] = []
    seen: set[str] = set()
    for rx, title in _OWNER_PATTERNS:
        for m in rx.finditer(text or ""):
            groups = [g for g in m.groups() if g]
            role = title
            if title == "medical":
                # "Glen Burnie, MD" is a town in Maryland: MD counts only for someone the page also calls Dr.
                if re.search(r",\s+(MD|DO)$", m.group(0)) and not re.search(rf"\bDr\.?\s+(?:[\w.]+\s+){{0,2}}{re.escape(groups[0].split()[-1])}\b", text):
                    continue
                role = "Doctor"
            if title == "Owner" and not re.match(r"(?i)owned|operated", m.group(0)):
                role = "Director"  # "our Seattle office is led by ..." names a leader, not the owner
            after = text[m.end():m.end() + 80]
            if title == "title" and (_other_company(after, site) or (after.startswith(",") and _quoted_from_elsewhere(after, site))):
                continue
            if title == "title":
                name_raw, role = groups[0], groups[1]
                groups = [name_raw]
            elif title == "title_first":
                role, groups = groups[0], [groups[1]]
            for raw in groups:
                nm = _clean_person(raw, text)
                if nm and nm.lower() not in seen:
                    seen.add(nm.lower())
                    found.append({"name": nm, "title": role, "source": "text"})
    return found[:8]


_CARD_JOB = (r"(owner|founder|co-?founder|ceo|coo|cfo|cto|president|principal|partner|shareholder|attorney|lawyer|manager|director|dentist|orthodontist|doctor|"
                         r"physician|surgeon|chiropractor|veterinarian|optometrist|broker|realtor|architect|engineer|estimator|superintendent|chef|stylist|therapist)")
# A job title starts with the job, or with at most three describing words, and nothing but punctuation or of/at/and follows it.
# "Doctor Referrals", "Your Food Truck's Tech Partner" and "Meet your dentist" are menu entries and slogans.
_CARD_TITLE = re.compile(rf"^(?!(?:your|our|my|meet|the|find|become|see|ask)\b)(?:[\w&'’-]+[\s,]+){{0,3}}?{_CARD_JOB}s?(?=\s*$|\s*[,&•·|/()–—-]|\s+(?:of|at|and|for)\b)", re.I)
_VENDOR_PARTNER = re.compile(r"\b(tech|technology|payment|care|insurance|trusted|preferred|media|delivery|business|channel|referral|solutions|supply)\s+partner", re.I)


def people_from_cards(blocks: list[str], site: str = "") -> list[dict]:
    """Team cards: a block that is only a name, with a short job title in the next block (or the one before)."""
    parts = [re.sub(r"\s+", " ", b).strip() for b in blocks if b.strip()]
    found: list[dict] = []
    page = " ".join(parts)
    for i, part in enumerate(parts):
        name = _clean_person(re.sub(r",\s*(DDS|DMD|MD|DO|DC|DPT|DVM|PhD|Esq|CPA|PE)\.?$", "", part), page) if len(part) <= 60 else None
        if not name or _CARD_TITLE.search(part):  # "Founding Partner" is a title, not a person
            continue
        title = next((t for t in (parts[i + 1] if i + 1 < len(parts) else "", parts[i - 1] if i else "") if len(t.split()) <= 8 and _CARD_TITLE.search(t) and not _VENDOR_PARTNER.search(t)), None)
        job = _CARD_TITLE.search(title) if title else None
        if job and not _quoted_from_elsewhere(title, site) and not (
                re.search(r"(?i)owner|founder|ceo|president", title) and (_other_company(title[job.end():] + " ", site) or re.search(r"(?i)\b(of|at)\s*$", title))):
            found.append({"name": name, "title": title[:80], "source": "text"})
    return found


def _email_is_persons(email: str, name: str) -> bool:
    """bbrittan@, bill.brittan@, brittan@ and bill@ all belong to Bill Brittan."""
    words = [w for w in re.findall(r"[a-z]+", name.lower().replace("'", "")) if w not in {"dr", "mr", "mrs", "ms"}]
    if len(words) < 2:
        return False
    first, last = words[0], words[-1]
    return re.sub(r"[^a-z]", "", email.split("@", 1)[0].lower()) in {first, last, first + last, last + first, first[0] + last, first + last[0], last + first[0]}


_HIDDEN = re.compile(r"(?is)<!--.*?(?:-->|$)|<style\b.*?(?:</style\s*>|$)")
_SCRIPT = re.compile(r"(?is)<script\b(?![^>]*ld\+json)[^>]*>(.*?)(?:</script\s*>|$)")


def extract_all(content: str, page_url: str = "", *, region: str = "US") -> dict[str, Any]:
    """Parse one page. Returns typed candidates with evidence plus the values that were rejected and why."""
    raw = _HIDDEN.sub(" ", content or "")  # styling code and comments name font designers and theme authors, never the business
    scripts = " ".join(_SCRIPT.findall(raw))
    raw = _SCRIPT.sub(" ", raw)
    p = _Page()
    try:
        p.feed(raw)
    except Exception:  # broken markup must not lose the regex-based fallbacks below
        pass
    site = _site_domain(page_url)
    ld = _jsonld_business(p.ldjson)
    text = re.sub(r"\s+", " ", " ".join(p.text)) if p.text else re.sub(r"<[^>]+>", " ", raw)
    rejected: list[dict] = []
    emails: dict[str, dict] = {}

    def add_email(addr: str, source: str, base_conf: float) -> None:
        a = _html.unescape(unquote(addr)).strip().lower()
        ok, why, factor = _email_ok(a, site)
        if not ok:
            if a and "@" in a:
                rejected.append({"field": "email", "value": a[:80], "reason": why})
            return
        domain_label = a.rsplit("@", 1)[1].split(".")[0]
        if site in _BOOKING_HOSTS and why == "third_party_domain" and domain_label in site:
            rejected.append({"field": "email", "value": a[:80], "reason": "booking_platform_address"})
            return
        # kklinelaw.com on kimklinelaw.com is the same firm; an agency's footer address is nothing like the site's name
        twin = SequenceMatcher(None, domain_label, site.split(".")[0]).ratio() >= 0.85
        if why == "third_party_domain" and not twin and source in ("text", "page_source", "obfuscated_text"):
            rejected.append({"field": "email", "value": a[:80], "reason": "third_party_domain_in_text"})  # "site by agency@..." footers
            return
        local = a.split("@", 1)[0]
        cur = emails.get(a)
        conf = round(base_conf * factor, 2)
        if not cur or conf > cur["confidence"]:
            emails[a] = {"value": a, "source": source, "kind": why, "role": bool(_ROLE.match(local)), "confidence": conf}

    if ld.get("email"):
        add_email(ld["email"].removeprefix("mailto:"), "jsonld", 0.95)
    md_links = re.findall(r"\[[^\]]*\]\(\s*<?([^)\s>]+)", raw)  # crawl4ai returns markdown: [text](url)
    bare_urls = re.findall(r"https?://[^\s)\]>\"']+", raw + " " + scripts)
    all_hrefs = [h for h, _, _ in p.anchors] + md_links + bare_urls
    for m in re.finditer(r'itemprop=["\']email["\'][^>]*?(?:content=["\']([^"\']+)["\']|>([^<]+)<)', raw, re.I):
        add_email((m.group(1) or m.group(2) or "").replace("mailto:", ""), "microdata", 0.9)
    for href in all_hrefs:
        if href.lower().startswith("mailto:"):
            add_email(href[7:].split("?", 1)[0], "mailto", 0.92)
    for h in p.cfemail:
        dec = _cf_decode(h)
        if dec:
            add_email(dec, "cloudflare_encoded", 0.9)
    # visible text: strip URLs first so a profile URL like tiktok.com/@brand@mail.com can never yield "brand@mail.com"
    scrub = re.sub(r"https?://\S+|www\.\S+|\b[\w.-]+\.(?:com|net|org|io|co|me|ly)/@?\S*", " ", text)
    scrub = re.sub(r"(?i)\s*[\[(\{]\s*at\s*[\])\}]\s*", "@", scrub)
    scrub = re.sub(r"(?i)\s*[\[(\{]\s*dot\s*[\])\}]\s*", ".", scrub)
    for m in _EMAIL_IN_TEXT.finditer(scrub):
        add_email(f"{m.group(1)}@{m.group(2)}", "obfuscated_text" if "[at]" in text.lower() or "(at)" in text.lower() else "text", 0.7)
    # raw-source fallback for pages whose email sits in an attribute or inline JS but outside visible text
    for m in _EMAIL_IN_TEXT.finditer(re.sub(r"https?://[^\s\"'<>]+", " ", _html.unescape(raw))):
        if m.group(0).lower() not in emails:
            add_email(m.group(0), "page_source", 0.55)
    # Scripts carry other companies' addresses (fonts, plugins, agencies), so only the business's own domain counts there.
    for m in _EMAIL_IN_TEXT.finditer(re.sub(r"https?://[^\s\"'<>]+", " ", _html.unescape(scripts)) if site else ""):
        if m.group(0).lower() not in emails and _email_ok(m.group(0), site)[1] == "business_domain":
            add_email(m.group(0), "page_source", 0.55)

    phones: dict[str, dict] = {}

    def add_phone(num: str, source: str, conf: float, kind: str = "phone") -> None:
        e164 = to_e164(num, _CALLING.get(region.upper(), "1")) if num else None
        if not e164:
            if num and len(re.sub(r"\D", "", num)) >= 7:
                rejected.append({"field": "phone", "value": num[:30], "reason": "invalid_number"})
            return
        if e164 not in phones or conf > phones[e164]["confidence"]:
            phones[e164] = {"value": e164, "raw": num.strip(), "source": source, "kind": kind, "confidence": conf}

    if ld.get("telephone"):
        add_phone(ld["telephone"], "jsonld", 0.93)
    for m in re.finditer(r'itemprop=["\']telephone["\'][^>]*?(?:content=["\']([^"\']+)["\']|>([^<]+)<)', raw, re.I):
        add_phone(m.group(1) or m.group(2) or "", "microdata", 0.9)
    for href in all_hrefs:
        if href.lower().startswith("tel:"):
            add_phone(unquote(href[4:]), "tel_link", 0.9)
    social: dict[str, dict] = {}
    link_hubs: list[str] = []
    candidates = all_hrefs + ld.get("same_as", []) + [v for k, v in p.meta.items() if k in ("og:see_also",)]
    for url in candidates:
        c = classify_social(url)
        if c:
            if c["platform"] == "whatsapp" and c["handle"]:
                add_phone("+" + c["handle"], "whatsapp_link", 0.75, "whatsapp")
            social.setdefault(c["platform"], c)
        elif any(_host(url) == h or _host(url).endswith("." + h) for h in LINK_HUBS) and url not in link_hubs:
            link_hubs.append(url)
        elif url.startswith("http") and any(x in _host(url) for x in _ALL_SOCIAL_HOSTS):
            rejected.append({"field": "social", "value": url[:80], "reason": "not_a_profile_url"})
    # Block by block as well as joined: "MA 02108<br>617-477-0543" reads as one bad number once joined.
    for part in [*p.text, text]:
        for m in PHONE_EXTRACT_RE.finditer(part):
            if not re.search(r"\bfax\b\W{0,4}$", part[max(0, m.start() - 12):m.start()], re.I):  # a fax is not a phone
                add_phone(m.group(0).strip(), "text", 0.6)

    address = ld.get("address")
    if not address:
        m = _US_ADDR.search(text)
        if m:
            address = {"streetAddress": m.group(1).strip(), "addressLocality": m.group(2).strip(), "addressRegion": m.group(3), "postalCode": m.group(4), "source": "text"}
    people = list(ld.get("people") or [])
    label = site.rsplit(".", 1)[0]
    for x in people_from_text(text, site) + people_from_cards(p.text, site):
        if re.sub(r"[^a-z]", "", x["name"].lower()) == label and re.search(r"(?i)\b(attorneys|lawyers|architects|partners)$", x.get("title") or ""):
            continue  # the firm's own name over its "Attorneys" menu
        same = next((q for q in people if q["name"].lower() == x["name"].lower()), None)
        if not same:
            people.append(x)
        elif x["title"] and not same.get("title"):
            same["title"] = x["title"]
    for m in _PERSON.finditer(text):
        name = re.sub(r"^Dr\.?\s+", "Dr. ", m.group(1)).strip()
        if _other_company(text[m.end():m.end() + 80], site):
            continue
        if name.lower().split()[0] not in {"our", "the", "meet", "contact", "about"} and not (set(re.findall(r"[a-z]+", name.lower())) & _NOT_A_NAME) and is_plausible_person(name) and not any(q["name"].lower() == name.lower().removeprefix("dr. ") for q in people):
            people.append({"name": name, "title": m.group(2), "source": "text"})
    people = [q for q in people if not _long_gone(q, text)]
    if site in _BOOKING_HOSTS:
        people = []
    for q in people:
        mine = [e for e in emails.values() if not e["role"] and _email_is_persons(e["value"], q["name"])]
        if len(mine) == 1:
            q.setdefault("email", mine[0]["value"])
            mine[0]["person"] = q["name"]
    return {
        "emails": sorted(emails.values(), key=lambda e: (-e["confidence"], e["role"])),
        "phones": sorted(phones.values(), key=lambda e: -e["confidence"]),
        "social": social, "link_hubs": link_hubs[:5], "business": ld, "address": address, "people": people[:40],
        "title": p.title[:200], "meta_description": (p.meta.get("og:description") or p.meta.get("description") or "")[:300],
        "rejected": [dict(t) for t in {tuple(sorted(r.items())) for r in rejected}][:40],
    }
