# LeadX: plan to win and launch as a SaaS

Written 30 November 2026 from a code audit of this repository and a review of competitor pricing and user reviews. Sources are linked inline.

## 1. Where we compete

LeadX finds local and small businesses for one ICP (for example "roofers in Dallas") and delivers them with contacts, scores and a CRM. That puts us between two groups.

| Group | Examples | What they are good at | Where users complain |
|---|---|---|---|
| Maps scrapers | Outscraper, Scrap.io, D7 Lead Finder | Every business on Google Maps, cheap per record | Emails cost extra; real cost per contactable lead is several times the headline. Outscraper is $3 per 1,000 records, but Maps, email finding and verification bill separately, about [$9 per 1,000 together](https://prospeo.io/s/outscraper-alternatives). One test found emails for only [8 of 20 businesses](https://zplatform.ai/ai-reviews/outscraper-google-maps-scraper-review/). No CRM. |
| B2B databases and sales platforms | Apollo, Clay, Instantly | Large person databases (Apollo), waterfall enrichment (Clay), email sending at volume (Instantly) | Apollo: [bounce rates of 15 to 35%](https://cleverly.co/blog/apollo-io-review) reported by users, weaker outside the US, credits that push upgrades. Clay: [$185 a month entry](https://salesmotion.io/blog/clay-pricing), two meters, costs climb. Instantly: sending, lead data and CRM are [separate subscriptions](https://masterinbox.com/blog/instantly-pricing). |

Competitor prices for reference: Apollo is [$49, $79 and $119 per seat a month](https://databar.ai/blog/article/apollo-pricing-2026) on annual billing. Clay is free, then $185 and $495 a month. Instantly sending is $47, $97 or $358 a month, and lead credits are a second subscription.

### Our position

**"Every business in your ICP, verified before you pay, in one price that includes the CRM."**

The promises a buyer can check in a side-by-side comparison:

1. **Coverage for small ICPs.** We go past Google's ~120-results-per-search cap by sweeping suburbs, ZIP codes and several query variants, and we merge Maps with OpenStreetMap, Overture, directories and registries. Scrap.io markets the same idea ([3,096 agencies in one NYC search vs about 20 per Serper call](https://scrap.io/en/serper-dev-vs-scrap-io-google-maps-scraper-comparison)), so it is table stakes, and we now have it.
2. **Pay for contactable leads only.** A lead counts against the plan only if it has a verified email or valid phone. Dead contacts are credited back automatically. This answers the Apollo bounce and Outscraper stacking complaints directly. The code already credits dead contacts (`credits.py`); the plan makes it the headline.
3. **One price.** Discovery, enrichment, verification, scoring, CRM, sequences and exports in one subscription. No add-on meters.
4. **Evidence on every field.** Each email, phone and owner name shows where it came from and when it was checked. Nobody in the table above shows this to users.
5. **Territory exclusivity.** On higher plans a lead in a territory is not sold to a competing customer for 90 days. Agencies care about this.
6. **Owner names for local businesses.** Apollo is weak on very small businesses; we take owners from the site's about and team pages, registries and licensing boards.

## 2. What the audit found

### Already strong
- Discovery now pages every Maps query to its end through `/places`, sweeps suburbs, and resumes across rounds. Live test: one query plus 6 suburbs returned 468 unique leads in 130s.
- Fetch cascade (direct, Scrapling, Playwright, Crawl4AI, self-hosted Firecrawl), contact extraction, entity resolution, outreach gate, suppression, unsubscribe, bounce handling, Stripe checkout and webhook, quota reservation, team roles and invites, dark and light theme in the app.
- Live pipeline: 15 of 15 and 24 of 25 leads assigned in 103 to 130s.

### Gaps that lose a comparison or a sale

**Self-serve funnel (biggest commercial gap)**
- No forgot/reset password page. Users who forget their password are stuck.
- No Google sign-in.
- No free trial (checkout sets no trial period).
- New users land on an empty dashboard. The 4-step onboarding wizard exists but nothing routes users to it.
- The pricing page promises "10 users", "API & webhooks" and "white-label" with no seat limit, no client API-key page and no white-label setting behind them. Either build them or remove the claims before launch.

**Website**
- The home page and pricing page are barely dark-mode aware, and marketing pages have no theme toggle.
- Missing pages: comparison pages (vs Apollo, vs Outscraper, vs Scrap.io, vs Clay), industry landing pages, help center, changelog, status, about, blog.
- `/docs` is a proposal-template tool, not documentation.

**Discovery**
- The directory catalog (about 55 directories) is imported but never called (`discover_web_catalog`).
- One free source (Overture) can crowd out the rest; source quotas are missing.
- Coverage memory (`global_discovery_coverage`) is written but never read, so runs repeat work.
- No ZIP-code sweep for a single small city; registries and licensing boards are not wired.

**Enrichment**
- Facebook and Twitter/X bios are not parsed; owner yield was 3 of 15 in the last run.
- Challenged sites (Cloudflare and similar) are skipped by design. See section 4.

**Verification and scoring**
- Two scorers compete (`score_lead_v3` and `lead_intelligence_6`) with different tier thresholds.
- The free SMTP mailbox probe needs outbound port 25, which most clouds block, so free-mail addresses stay "unverified".

**CRM, delivery and outreach**
- HubSpot, Salesforce, Pipedrive, Close and GoHighLevel push exist in code; the integrations UI needs to show them and be tested.
- No Instantly or Smartlead API push (CSV only).
- One SMTP account only; no mailbox pool with warm-up and rotation.
- Activities and Today pages are thin; no saved-search alerts confirmed.

**Agents**
- 31 agents are registered. Several are thin or plan-only (`experiment`, `campaign_optimizer`). Users should see only agents that produce a visible result.

## 3. The week

The order is set by what blocks revenue. P0 items must ship to launch; P1 items ship if time allows; P2 moves to week 2.

### Day 1: decisions and production foundation
- P0 Decisions from section 6 (positioning, prices, paid providers, host, domain).
- P0 Production server: a VPS with Docker running `docker-compose.production.yml` behind Caddy on your domain, with HTTPS, backups of the Supabase project, and error alerts.
- P0 Stripe live products and prices matching `app/core/plans.py`; webhook pointed at production.
- P0 Apply for Amazon SES production access (approval can take days, so start now).
- P0 Measure the real cost per delivered lead (Serper pages, search fallback, compute) from run telemetry, so prices have a margin.

### Day 2: self-serve funnel
- P0 Forgot and reset password (Supabase supports it; we add the pages and email).
- P0 Google sign-in through Supabase.
- P0 New users go straight to the onboarding wizard and see sample leads from the shared pool for their ICP within a minute, before their first full run finishes.
- P0 Free trial: 7 days or 50 verified leads, no card. Trial end leads to checkout.
- P0 Make pricing claims true or remove them: seat limits per plan, API keys page, drop white-label until it exists.
- P1 Usage meter in the app header ("312 of 500 leads this month"), with an upgrade button when 80% is used.

### Day 3: discovery depth for small ICPs
- P0 ZIP-code sweep for a city, not only suburbs, so a small ICP in one city is exhausted.
- P0 Wire the directory catalog into the pipeline, with per-source quotas so no source crowds out the others.
- P0 Read coverage memory: skip exhausted query and location pairs, resume from the last page.
- P1 Registries and licensing boards for 3 trades in 2 states (owner names), each checked live before relying on it.
- P1 Google Places as a second Maps source (per-SKU free monthly caps), if you approve the key.

### Day 4: enrichment, verification and scoring
- P0 One scorer: merge the two into one with one set of tier thresholds, and show the "why this score" breakdown on every lead.
- P0 Verification that reaches free-mail addresses: either a small verifier on a host with port 25 open (free; confirm the host allows it), or a paid verifier key (MillionVerifier, ZeroBounce and others are already supported in code).
- P0 Deliver only verified-contactable leads; automatic credit-back for bounces and dead numbers.
- P1 Owner names from about and team page text with stricter checks; Facebook business page "About" through search snippets.
- P1 Re-verify shared-pool leads older than 30 days before handing them out.

### Day 5: CRM, delivery and outreach
- P0 Integrations page shows HubSpot, Pipedrive and the others, with a live test of each push.
- P0 Mailbox pool: several SMTP mailboxes, each with a daily cap and a warm-up ramp, sends rotated across them, stop on bounces.
- P1 Instantly and Smartlead API push.
- P1 Saved-search alerts: a daily email of new leads matching the ICP.
- P1 Unified replies inbox across mailboxes; Today page with tasks due.

### Day 6: website and design
- P0 Home and pricing pages fully support dark and light themes, with a toggle on marketing pages.
- P0 Comparison pages: vs Apollo, vs Outscraper, vs Scrap.io, vs Clay, each with a factual table and sources.
- P0 Five industry landing pages (roofers, HVAC, dentists, med spas, agencies) for search traffic.
- P1 Help center with getting-started articles, changelog, status page, about page.
- P1 Design pass on the 10 most-used app screens in both themes; accessibility check (contrast, keyboard, labels).

### Day 7: hardening and launch
- P0 Full end-to-end test on production: signup, onboarding, trial, first run, checkout, upgrade, cancel, export, CRM push.
- P0 Load test the API and worker at expected launch traffic.
- P0 Security review: auth, tenant isolation, rate limits, secrets, headers (re-run the checks that passed earlier on production).
- P0 Legal: terms, privacy, DPA and acceptable-use pages reviewed; CAN-SPAM footer and unsubscribe on every email; EU/UK exclusion stays on.
- P0 Launch checklist and rollback plan.

### Weeks 2 to 4 (P2)
Chrome extension, Clay-style enrichment table, white-label for agencies, SSO and MFA, more registries, more industries' synonyms, Instantly-style warm-up network (only if legal review allows), affiliate program.

## 4. Things we will not build, and what we do instead

- **CAPTCHA solving or anti-bot bypass.** It breaks site terms, gets our IPs and providers blocked, and is the exact behaviour Google cited when it sued SerpApi (IP rotation, fingerprinting and CAPTCHA solvers, [per this report](https://www.androidheadlines.com/2026/07/court-dismisses-google-lawsuit-against-serpapi-scraping.html)). The court dismissed Google's DMCA claims, but a SaaS business should not rest on winning that fight. Instead, a challenged site's data comes from other routes: Maps and directory listings for the same business, web archives and Common Crawl, registries, search snippets, and a review queue. We will measure how many leads this loses; in recent runs the loss was small.
- **Logged-in scraping of personal social profiles.** It breaks Instagram's and Facebook's terms and creates privacy risk. Public business pages and search snippets only.
- **Sending cold email through Resend or Brevo.** Both prohibit it ([Resend](https://resend.com/legal/acceptable-use), [Brevo](https://www.brevo.com/legal/antispampolicy/)). They stay for system email only.

## 5. Risks

- **One week is tight.** The P0 list is achievable; P1 items will partly slip. Launch with P0 and say so on the changelog.
- **Unit economics are unmeasured.** Deep sweeps cost one Serper credit per page of 10 places. Prices must be set after Day 1 measurement.
- **Deliverability.** New sending domains need 3 to 4 weeks of warm-up; customers who blast on day one will blame us. The mailbox pool enforces caps.
- **SES approval** is not guaranteed for cold outreach. Customers can connect their own mailboxes meanwhile.
- **Scraping law** is unsettled. Public data only, honor robots.txt, opt-out handling, EU/UK excluded by default.

## 6. Decisions needed from the owner

1. **Positioning:** local and small-business leads first (recommended), or also person-level B2B like Apollo?
2. **Prices:** decided on 25 December 2026: Starter $29, Growth $99, Agency $299 a month ($23, $79, $239 a month when billed yearly), with 300, 1,500 and 6,000 verified leads. Should a "lead" mean a verified-contactable lead (recommended)?
3. **Paid providers to fund:** a paid email verifier (recommended), Google Places key, more Serper credits.
4. **Host and domain:** which VPS provider and which domain for the app and for sending.
5. **Stripe:** live account ready?
6. **CAPTCHA:** confirm you accept section 4.

## 7. Progress (30 November 2026)

Done and tested:
- Forgot and reset password pages; "Forgot password?" on login.
- Self-serve signup now works end to end: a verified user with no workspace gets a Free workspace and lands in onboarding (before, they hit "not linked to a client workspace").
- Onboarding sample preview finds pool leads for the typed industry and city (it always returned 0).
- Pricing page claims match the product: unlimited teammates (true, no seat limits), CRM push named, "10 users" and "white-label" removed, Free goes to signup, "Talk to sales" goes to contact.
- Landing page: positioning, "Start free" CTAs. New /compare page with sourced facts on Apollo, Outscraper, Clay and Instantly.
- Usage meter in the app header ("312 / 500 leads").
- Optional free trial on a workspace's first paid checkout (`STRIPE_TRIAL_DAYS`).
- Discovery: ZIP-code sweep inside a city, sub-areas scanned 4 at a time and stopped at the first stale page. Live: med spas in Austin went from about 120 (one search) to about 200 unique leads, using 90 Serper calls in about 2 minutes.
- One score and tier per lead: the qualification agent stored a second scale and rewrote delivered tiers (a lead the pipeline rated B 62 was stored as C 44).
- Connected CRMs and webhooks now receive every delivered lead automatically; the push job existed but nothing queued it.

Still open (need decisions or keys): production host and domain, Stripe live prices, SES approval, a paid email verifier or a port-25 host, Google sign-in (needs the Google provider enabled in Supabase), mailbox pool for sending, directory catalog wiring, help center and industry pages.

### Email and GTM (30 November 2026, second pass)
- Follow-ups reply in the first email's thread ("Re:" subject plus In-Reply-To/References), for SES, SMTP, Brevo and Resend. Turn off with `SEQUENCE_THREAD_FOLLOWUPS=0`.
- Sending pauses itself for a workspace above 3% hard bounces or 0.3% spam complaints over 14 days (minimum 50 emails), notifies the owner, and resumes when the rate falls. Thresholds are env-configurable (`AUTO_PAUSE_*`).
- Email settings show SPF, DMARC, current bounce and complaint rates, and whether sending is paused.
- Any human reply now stops the sequence ("question" and "unclassified" replies used to keep the follow-ups going).
- Out-of-office replies push the next follow-up to the day after the stated return date.
- AI drafts with spam wording, more than three links or no ask are held for review even on auto-send campaigns.
- Sequences show reply rate and positive-reply rate per contacted lead.
- Fixed: SES sends never stored their message id, so their replies and bounces could not be matched to the send.

Still open: mailbox pool and rotation, per-recipient-provider throttles, A/B variants in the send path, multichannel (call, LinkedIn) task steps.
