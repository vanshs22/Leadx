"""One place that turns an industry name into the search terms people actually use for it.

A single Google search tops out near 120 results, so each distinct term (electrician / electrical contractor / ...) reaches
businesses the others miss. Discovery used to expand only 10 industries; anything else searched the bare word once."""
from __future__ import annotations

_T = {
    "electrician": ["electrician", "electrical contractor", "commercial electrician", "residential electrician", "electrical services"],
    "plumber": ["plumber", "plumbing company", "plumbing contractor", "emergency plumber", "drain cleaning"],
    "hvac": ["HVAC contractor", "air conditioning repair", "heating and cooling", "furnace repair", "AC installation"],
    "roofer": ["roofing contractor", "roofer", "roof repair", "roof replacement", "commercial roofing"],
    "landscaper": ["landscaping company", "lawn care service", "landscape contractor", "lawn maintenance", "tree service"],
    "cleaning": ["cleaning service", "janitorial service", "maid service", "commercial cleaning", "house cleaning"],
    "pest control": ["pest control", "exterminator", "termite control", "rodent control"],
    "painter": ["painting contractor", "house painter", "commercial painting", "interior painting"],
    "general contractor": ["general contractor", "home remodeling", "construction company", "kitchen remodeling", "home builder"],
    "flooring": ["flooring contractor", "flooring store", "hardwood floor installation", "tile installation"],
    "solar": ["solar installer", "solar panel company", "solar energy contractor"],
    "auto repair": ["auto repair shop", "mechanic", "car repair", "auto service center", "brake repair"],
    "moving": ["moving company", "movers", "local movers", "commercial moving"],
    "locksmith": ["locksmith", "emergency locksmith", "commercial locksmith"],
    "dentist": ["dentist", "dental clinic", "cosmetic dentist", "family dentistry", "orthodontist"],
    "chiropractor": ["chiropractor", "chiropractic clinic", "back pain clinic"],
    "veterinarian": ["veterinarian", "animal hospital", "vet clinic", "pet clinic"],
    "real estate": ["real estate agent", "real estate agency", "realtor", "property management"],
    "accountant": ["accountant", "CPA firm", "tax preparation", "bookkeeping service"],
    "lawyer": ["law firm", "attorney", "lawyer", "personal injury attorney", "business lawyer"],
    "insurance": ["insurance agency", "insurance agent", "independent insurance broker"],
    "marketing agency": ["marketing agency", "digital marketing agency", "SEO company", "advertising agency", "web design company"],
    "it services": ["IT services", "managed service provider", "computer repair", "IT support company", "cybersecurity company"],
    "restaurant": ["restaurant", "local restaurant", "family restaurant", "catering company"],
    "gym": ["gym", "fitness center", "personal trainer", "yoga studio", "crossfit"],
    "salon": ["hair salon", "beauty salon", "barber shop", "nail salon", "day spa"],
    "photographer": ["photographer", "wedding photographer", "portrait studio", "video production company"],
    "daycare": ["daycare", "child care center", "preschool", "learning center"],
    "towing": ["towing service", "roadside assistance", "tow truck"],
    "trucking": ["trucking company", "freight company", "logistics company", "courier service"],
    "medspa": ["med spa", "medical spa", "aesthetics clinic", "botox clinic"],
    "wellness": ["wellness center", "chiropractic", "massage therapy"],
    "saas": ["software company", "SaaS", "software development company"],
}
_ALIASES = {"electricians": "electrician", "plumbers": "plumber", "plumbing": "plumber", "roofing": "roofer", "roofers": "roofer",
            "landscaping": "landscaper", "lawn care": "landscaper", "hvac contractor": "hvac", "heating": "hvac", "contractor": "general contractor",
            "contractors": "general contractor", "construction": "general contractor", "cpa": "accountant", "accounting": "accountant",
            "attorney": "lawyer", "law firm": "lawyer", "dental": "dentist", "dentists": "dentist", "vet": "veterinarian", "realtor": "real estate",
            "marketing": "marketing agency", "it": "it services", "cleaner": "cleaning", "maid": "cleaning", "mechanic": "auto repair",
            "med spa": "medspa", "movers": "moving", "restaurants": "restaurant", "gyms": "gym", "salons": "salon"}


def canonical(industry: str) -> str:
    key = (industry or "").strip().lower()
    return _ALIASES.get(key, key)


def same_trade(industry: str) -> list[str]:
    """Every way one trade gets written, so saved leads are shared between "plumber", "plumbers" and "plumbing"."""
    key = canonical(industry)
    words = {(industry or "").strip().lower(), key, *(a for a, k in _ALIASES.items() if k == key)}
    words |= {t.lower() for t in _T.get(key, [])[:1]}  # "hvac contractor", "roofing contractor"
    words |= {w + "s" for w in words if not w.endswith(("s", "ing"))}
    return sorted(w for w in words if w)


def terms(industry: str) -> list[str]:
    """Search terms for an industry, most specific first. Unknown industries still get four useful variants."""
    key = canonical(industry)
    if key in _T:
        return list(_T[key])
    base = (industry or "").strip()
    return [base, f"{base} company", f"{base} services", f"{base} near me"] if base else []
