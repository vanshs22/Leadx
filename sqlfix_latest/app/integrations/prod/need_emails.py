"""One email and two follow-ups for each need, written by a person. Each says only what we saw: no results, no numbers, no promises."""
from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any, Optional

# need: (subject, first email, follow-up, what the last note calls it)
EMAILS: dict[str, tuple[str, str, str, str]] = {
    "no_website": ("{company}: website", "I looked for a website for {company} and could not find one. People who search before they call may end up with someone else.",
                   "A simple page with your number, hours and services is often enough to start. I can show you a draft.", "a website"),
    "no_online_booking": ("Booking at {company}", "I was on your website and could not find a way to book online. Someone looking after you close has to wait and call.",
                          "Online booking can sit next to your phone number, so callers still call. I can show you how it would look.", "online booking"),
    "slow_or_broken_site": ("{company} on a phone", "I opened your website and it {detail}. Many visitors leave when that happens.",
                            "This is usually a small job, not a new website. I can send you what I would change first.", "the website"),
    "missing_page_basics": ("{company} in search results", "Your home page has no {missing} set. Search engines use that to describe you in their results.",
                            "It takes little work to fix. I can write the wording for you to check.", "your search listing"),
    "ads_without_capture": ("Your ads and {company}", "Your website loads ad tracking, but I found no form or online booking on the home page. A visitor from an ad can only call.",
                            "A short form on that page catches the people who will not phone. I can show you an example.", "the ad page"),
    "new_business": ("Congratulations on {company}", "I saw {company} in the public records as newly opened. The first months are when most things get set up.",
                     "If it helps, I can send a short list of what I would sort out first.", "getting set up"),
    "new_website": ("Your new website", "I noticed the web address for {company} was registered recently. Good time to get the basics right.",
                    "I can look it over and send you what I find, in plain words.", "the new website"),
    "hiring_front_desk": ("Your front desk opening", "I saw you are hiring for the front desk at {company}. Calls can pile up while a seat is empty.",
                          "Part of that work can be covered while you hire. I can show you what that looks like.", "the front desk"),
    "hiring_marketing": ("Your marketing opening", "I saw {company} is hiring for marketing. Outside help can carry the work while you look, or instead.",
                         "I can send a short outline of what I would do in the first month.", "marketing help"),
    "hiring_sales": ("Your sales opening", "I saw {company} is hiring salespeople. New hires do better with a list of who to call.",
                     "I can send an outline of how I would help them get started.", "your new sales people"),
    "hiring": ("Hiring at {company}", "I saw {company} has openings right now. Growth like that usually adds work behind the scenes.",
               "If some of that work is slowing you down, I can suggest where to start.", "the extra work"),
    "permit_or_expansion": ("Your new filing", "I saw a recent permit filing for your address. It looks like {company} is building or growing.",
                            "Projects like that go easier when suppliers are lined up early. I can send what I offer.", "the project"),
    "review_drop": ("{company} reviews", "Your rating has slipped recently. New customers often read the latest reviews first.",
                    "Replying to reviews and asking happy customers for theirs helps. I can show you a simple routine.", "your reviews"),
    "negative_reviews_unanswered": ("A review about {company}", "Some recent reviews of {company} have no reply. Readers notice that.",
                                    "I can draft replies for you to approve, in your own voice.", "review replies"),
    "tools_in_use": ("{company} and {tools}", "I saw your website uses {tools}. I work with businesses that run on it.",
                     "If anything about that setup gets in your way, tell me and I will say whether I can help.", "your setup"),
}

_DETAIL = {"slow load": "took a long time to load", "not mobile friendly": "was hard to use on a phone"}


def strongest(signals: list[dict], needs: tuple[str, ...]) -> Optional[dict]:
    """The strongest current signal of this audience's needs that we have an email for."""
    now = datetime.now(timezone.utc).isoformat()
    ok = [s for s in signals if s.get("signal_type") in needs and s.get("signal_type") in EMAILS and str(s.get("expires_at") or now) >= now]
    return max(ok, key=lambda s: float(s.get("strength") or 0), default=None)


def render(signal: dict, step: int, *, company: str, owner: str, offer: str, sender: str) -> Optional[dict[str, str]]:
    """Email ``step`` (1 to 3) for this need, or None when we have none or lack a word the sentence needs."""
    entry = EMAILS.get(str(signal.get("signal_type")))
    if not entry or step not in (1, 2, 3):
        return None
    seen = signal.get("evidence") or {}
    # one line each: these come from scraped pages and must not add mail headers or paragraphs
    words = {k: " ".join(str(v or "").split())[:120] for k, v in
             {"company": company, "detail": _DETAIL.get(seen.get("detail"), ""), "missing": seen.get("missing"), "tools": seen.get("tools")}.items()}
    if any("{%s}" % k in "".join(entry) and not v for k, v in words.items()):
        return None
    subject, first, follow, topic = (part.format(**words) for part in entry)
    name = (str(owner or "").split() or ["there"])[0]
    offer = " ".join(str(offer or "").split())[:160].rstrip(".")
    body = {1: [first, f"What we do: {offer}." if offer else "", "Worth a 10 minute call this week?"],
            2: [follow, "Shall I send it?"],
            3: [f"I will stop here so I do not fill your inbox. If {topic} is worth a look later, reply to this and I will pick it up."]}[step]
    paragraphs = [f"Hi {name},", *filter(None, body), " ".join(str(sender or "").split())]
    paragraphs = [p for p in paragraphs if p]
    return {"subject": subject, "body_text": "\n\n".join(paragraphs), "body_html": "".join(f"<p>{html.escape(p)}</p>" for p in paragraphs)}
