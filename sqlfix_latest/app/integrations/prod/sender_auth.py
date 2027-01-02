"""Sending-domain authentication check: SPF and DMARC records, as Gmail, Yahoo and Microsoft require of bulk senders.

DKIM for a tenant domain is verified by SES itself (ses_domain.get_domain_status); this covers the two DNS records it does not."""
from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger("lead_engine.sender_auth")


def _txt(name: str) -> list[str] | None:
    """TXT strings for a name; [] when it has none; None when DNS could not answer."""
    if (fixed := _fixture(name)) is not None:
        return fixed
    import dns.resolver
    try:
        return [b"".join(r.strings).decode("utf-8", "ignore") for r in dns.resolver.resolve(name, "TXT", lifetime=8)]
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except Exception as exc:
        logger.info("TXT lookup failed for %s: %s", name, type(exc).__name__)
        return None


def _cname(name: str) -> list[str] | None:
    """CNAME targets for a name; same three answers as _txt."""
    if (fixed := _fixture(name)) is not None:
        return fixed
    import dns.resolver
    try:
        return [str(r.target) for r in dns.resolver.resolve(name, "CNAME", lifetime=8)]
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except Exception as exc:
        logger.info("CNAME lookup failed for %s: %s", name, type(exc).__name__)
        return None


def _fixture(name: str) -> list[str] | None:
    """Test hook, like RESEND_API_BASE: DNS answers from a JSON file. Ignored in production and staging."""
    path = os.getenv("LEADX_DNS_FIXTURE", "").strip()
    if not path or os.getenv("ENVIRONMENT", "development").strip().lower() in ("production", "prod", "staging"):
        return None
    try:
        with open(path) as f:
            return json.load(f).get(name, [])
    except FileNotFoundError:
        return []


def evaluate(domain: str, root_txt: list[str] | None, dmarc_txt: list[str] | None) -> dict:
    spf = [t for t in (root_txt or []) if t.lower().startswith("v=spf1")]
    dmarc = [t for t in (dmarc_txt or []) if t.lower().startswith("v=dmarc1")]
    policy = next((p.split("=", 1)[1].strip().lower() for t in dmarc[:1] for p in t.split(";") if p.strip().lower().startswith("p=")), None)
    problems = []
    if root_txt is None or dmarc_txt is None:
        problems.append("DNS did not answer; try again in a minute.")
    if root_txt is not None and not spf:
        problems.append(f"No SPF record on {domain}. Add a TXT record starting with v=spf1 that includes your sending provider.")
    if len(spf) > 1:
        problems.append(f"{domain} has {len(spf)} SPF records; a domain must have exactly one, so receivers treat this as an SPF failure.")
    if dmarc_txt is not None and not dmarc:
        problems.append(f"No DMARC record. Add a TXT record at _dmarc.{domain} such as v=DMARC1; p=none; rua=mailto:you@{domain}")
    return {"domain": domain, "spf": spf[0] if len(spf) == 1 else None, "dmarc": dmarc[0] if dmarc else None,
            "dmarc_policy": policy, "ok": not problems, "problems": problems}


def check_domain(domain: str) -> dict:
    domain = (domain or "").strip().lower().lstrip("@")
    if not domain or "." not in domain:
        return {"domain": domain, "ok": False, "problems": ["No sending domain configured."]}
    return evaluate(domain, _txt(domain), _txt(f"_dmarc.{domain}"))
