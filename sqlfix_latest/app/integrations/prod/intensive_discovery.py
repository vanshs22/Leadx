"""The 1,000 site lanes: public sites, each searched four ways.

``routes.py`` runs them through the search service. Nothing here fetches a search engine's result pages: Google's
robots.txt disallows that.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from app.integrations.prod import egress
from app.integrations.prod.net_safety import assert_public_url
from app.integrations.prod.utils import extract_domain

# 180+ established public web destinations. Each becomes several independent
# Google site-restricted lanes, yielding >500 discovery lanes without pretending
# that each lane is a separate paid database.
CURATED_DOMAINS = [
    # Global/local business directories
    "yellowpages.com","bbb.org","manta.com","superpages.com","mapquest.com","chamberofcommerce.com","alignable.com","angi.com","thumbtack.com","yelp.com","foursquare.com","tripadvisor.com","hotfrog.com","brownbook.net","cylex.us.com","merchantcircle.com","citysearch.com","dexknows.com","local.com","insiderpages.com","judysbook.com","showmelocal.com","ezlocal.com","finduslocal.com","opendi.us","kompass.com","europages.com","wlw.com","192.com","freeindex.co.uk","yell.com","411.ca","yellowpages.ca","yellowpages.com.au","yellowpages.in","justdial.com","sulekha.com","indiamart.com","tradeindia.com","exportersindia.com","nearbuy.com","magicpin.in","urbanpro.com","practo.com","lybrate.com","zomato.com","swiggy.com","houzz.com","porch.com","homeadvisor.com","homeguide.com","bark.com","threebestrated.com","expertise.com","upcity.com","clutch.co","goodfirms.co","designrush.com","sortlist.com","themanifest.com","agencyvista.com","bark.com","crowdcreate.us",
    # Software/startups/reviews
    "g2.com","capterra.com","getapp.com","softwareadvice.com","sourceforge.net","alternativeto.net","trustpilot.com","trustradius.com","producthunt.com","wellfound.com","crunchbase.com","dealroom.co","owler.com","tracxn.com","techcrunch.com","venturebeat.com","sifted.eu","tech.eu","betakit.com","builtin.com","startups.com","f6s.com","gust.com","angellist.com","ycombinator.com","500.co","techstars.com","seedtable.com","startupblink.com","startupgrind.com","femalefoundersfund.com","nfx.com","openvc.app","foundersuite.com","gust.com",
    # Jobs / employer directories / talent ecosystems
    "indeed.com","glassdoor.com","ziprecruiter.com","linkedin.com","naukri.com","monster.com","dice.com","careerbuilder.com","simplyhired.com","jobgether.com","talent.com","jooble.org","adzuna.com","jobcase.com","flexjobs.com","remotive.com","remoteok.com","weworkremotely.com","builtin.com","hired.com","wellfound.com","lever.co","greenhouse.io","workable.com","ashbyhq.com","smartrecruiters.com","jobvite.com","icims.com","rippling.com",
    # Developer / project / package ecosystems
    "github.com","gitlab.com","bitbucket.org","sourceforge.net","huggingface.co","pypi.org","npmjs.com","rubygems.org","packagist.org","crates.io","nuget.org","maven.org","docker.com","hub.docker.com","kaggle.com","paperswithcode.com","zenodo.org","figshare.com","osf.io","arxiv.org","researchgate.net","dev.to","hashnode.com","stackoverflow.com","producthunt.com","devpost.com","replit.com","glitch.com","vercel.com","netlify.com",
    # News / press / company announcements
    "businesswire.com","prnewswire.com","globenewswire.com","einpresswire.com","accesswire.com","newswire.com","prweb.com","benzinga.com","forbes.com","fortune.com","inc.com","entrepreneur.com","fastcompany.com","businessinsider.com","wsj.com","reuters.com","apnews.com","theguardian.com","techradar.com","zdnet.com","siliconangle.com","martechseries.com","aithority.com","techbullion.com","hackernoon.com","medium.com","substack.com",
    # Registries / government / procurement
    "sec.gov","opencorporates.com","companieshouse.gov.uk","data.gov","sam.gov","usaspending.gov","usa.gov","gov.uk","canada.ca","abr.business.gov.au","asic.gov.au","europa.eu","europa.eu","europages.com","sba.gov","irs.gov","ftc.gov","fda.gov","gsa.gov","census.gov","bls.gov","nces.ed.gov","ed.gov","grants.gov","nih.gov","nsf.gov","sbir.gov","ted.europa.eu","find-tender.service.gov.uk","buyandsell.gc.ca","canadabuys.canada.ca",
    # Real estate / construction / professional services
    "zillow.com","realtor.com","redfin.com","realtor.ca","rightmove.co.uk","zoopla.co.uk","99acres.com","magicbricks.com","housing.com","nobroker.in","proptiger.com","commonfloor.com","commercialcafe.com","crexi.com","loopnet.com","propertyshark.com","buildzoom.com","dnb.com","dnb.com","architecturaldigest.com","archdaily.com","construction.com","constructconnect.com","thebluebook.com","manta.com",
    # Medical / education / legal / finance directories
    "healthgrades.com","zocdoc.com","vitals.com","webmd.com","doctor.com","ratemds.com","doximity.com","psychologytoday.com","therapyden.com","goodtherapy.org","findatopdoc.com","medpages.info","practo.com","lawyers.com","avvo.com","findlaw.com","justia.com","martindale.com","superlawyers.com","nolo.com","lawtally.com","chambers.com","bestlawyers.com","clutch.co","crunchbase.com","collegesimply.com","niche.com","greatschools.org","privateschoolreview.com","university.com",
    # Hospitality / food / travel / events
    "opentable.com","resy.com","tripadvisor.com","expedia.com","booking.com","hotels.com","kayak.com","vrbo.com","airbnb.com","yelp.com","restaurantguru.com","restaurantji.com","grubhub.com","doordash.com","ubereats.com","foursquare.com","eventbrite.com","meetup.com","10times.com","allevents.in","weddingwire.com","theknot.com",
    # B2B / manufacturers / wholesale / marketplaces
    "thomasnet.com","globalsources.com","made-in-china.com","alibaba.com","aliexpress.com","indiamart.com","tradeindia.com","ec21.com","go4worldbusiness.com","exporthub.com","kompass.com","europages.com","directindustry.com","machinedesign.com","mfg.com","xometry.com","faire.com","fairewholesale.com","range.me","wholesalecentral.com","doordash.com",
    # Social/public communities
    "facebook.com","instagram.com","x.com","threads.net","tiktok.com","youtube.com","reddit.com","pinterest.com","quora.com","medium.com","substack.com","discord.com","meetup.com","telegram.org",
]
CURATED_DOMAINS = list(dict.fromkeys(CURATED_DOMAINS))

LANE_TEMPLATES = (
    'site:{domain} "{industry}" "{location}"',
    'site:{domain} "{industry}" "{location}" contact',
    'site:{domain} "{industry}" "{location}" company',
    'site:{domain} "{industry}" "{location}" business',
)

@dataclass(frozen=True)
class SourceLane:
    name: str
    domain: str
    query_template: str
    category: str = "web_search"

SOURCE_LANES: tuple[SourceLane, ...] = tuple(
    SourceLane(f"google_site_{i:04d}", d, t)
    for i, (d, t) in enumerate(
        ((d, t) for d in CURATED_DOMAINS for t in LANE_TEMPLATES), 1
    )
)[:1000]


def source_lane_count() -> int:
    return len(SOURCE_LANES)


async def validate_source_domain(domain: str, timeout: float = 8.0) -> dict[str, Any]:
    """Validate a source before scheduling it. No crawling occurs for invalid hosts."""
    url = f"https://{domain}/"
    blocked = await assert_public_url(url)
    if blocked:
        return {"valid": False, "domain": domain, "reason": blocked}
    try:
        async with egress.client(timeout=timeout, follow_redirects=True, headers={"User-Agent": "Acelune-Discovery/4.0"}) as client:
            r = await client.get(url)
        final_domain = extract_domain(str(r.url)) or ""
        ok = r.status_code < 500 and bool(final_domain)
        return {"valid": ok, "domain": domain, "status": r.status_code, "final_domain": final_domain, "reason": None if ok else f"http_{r.status_code}"}
    except Exception as exc:
        return {"valid": False, "domain": domain, "reason": str(exc)[:180]}
