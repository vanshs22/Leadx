# Acelune (LeadX): where the project stands

Date: 26 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`. Zip of that folder: `leadx-code.zip`.

## Plan progress

- **Phase 1 (Proxy + hardening): Done.** Optional rotating proxy pool is wired and safe by default.
- **Phase 2 (Discovery & enrichment): Started.** Opt-in AI research notes helper added (`research_notes.py`). Full multi-provider waterfall + Claygent-style agent is future work.
- **Phase 3 (Outreach / Instantly-level): Not started.** Existing sequences and deliverability gates remain.
- **Phase 4 (CRM polish): Not started.** Existing CRM, stages, and exports remain.
- **Phase 5 (Differentiation): Partial.** Competitive positioning documented; one-prompt mission mode and vertical packs are future.

## Done

- **Lead discovery:** one route list, 1,000 site lanes + 1,230 catalog lanes, maps, public registries, lead bank. Background orders of 500–50,000 leads.
- **Enrichment:** waterfall for email, phone, owner name, title and team. Duplicate checks and scoring.
- **Directory discovery:** town category pages with robots.txt respect and rate limiting.
- **Optional proxy system:** `tools/proxyfinder.py` + `app/integrations/prod/proxy_pool.py`. Rotates clean proxies for directory pages, public SearXNG, and site/enrichment fetches **only when** `PROXY_POOL_URL` or `PROXY_POOL_FILE` is set. Empty = direct requests (unchanged). Bad proxies cooled down. Internal hosts, Supabase, payments, and keyed APIs never proxied.
- **Opt-in AI research notes:** `app/integrations/prod/research_notes.py` builds structured notes from signals already on the lead. Callers must opt in; existing paths unchanged.
- **SearXNG** in production compose (Google engines removed).
- **Payments:** Stripe, Razorpay, NOWPayments. Pricing: Starter $29, Growth $99, Agency $299, Managed $699/mo.
- **Product:** dark theme, Acelune branding, bulk order screen, CRM, email sequences, agency and admin pages.
- **Database:** latest migrations applied.
- **Deployment:** Oracle ARM guide in `sqlfix_latest/docs/DEPLOY.md`.

## Tested

Proxy pool tests and the prior full suite (3,663 passed on PR #5) cover the proxy path. Research notes unit tests added. Quality runs (200 leads each, directory pages only):

| Order | Phone | Email | Named person | Seconds |
|---|---|---|---|---|
| Dentists, Texas | 100% | 67.5% | 100% | 151 |
| Plumbers, Washington | 100% | 50.5% | 63.5% | 157 |
| Restaurants, New York | 100% | 72% | 5% | 196 |
| Dentists, London | 100% | 81% | 53% | 81 |

Duplicates ≤0.5%. Website match ~91–94%.

## Competitive positioning

| Need | Apollo | Clay | Instantly | HubSpot | Acelune |
|---|---|---|---|---|---|
| Discovery | Credit-gated DB | 200+ paid providers | SuperSearch credits | Inbound | Free maps + directories + registries + optional proxy |
| Enrichment | Credits | Waterfall + Claygent | Credits | Partner | Built-in waterfall + opt-in research notes |
| Outreach | Sequences | Basic | Multi-inbox | Full suite | Sequences + deliverability gates |
| Pricing | $49–119/seat + credits | $185–495+ | $47+ + credits | Free→$800+ | Flat $29–699 |
| Autonomy | Filters | Tables | Campaigns | CRM | Background bulk orders + scoring + CRM |

## Decisions

- State-wide / large geo orders: directories are useful for town-level and shortfall cases; on large state orders map/registry data already fills most leads. Prefer maps first for speed (documented; not hard-coded to avoid changing working behavior).
- Proxy rotation is opt-in only.

## Left to do (needs keys or your input)

1. Create the 8 Stripe prices (`STRIPE_PRICE_*`).
2. Put `SERPER_API_KEY` (with credits) on the server.
3. Create `SOCRATA_APP_TOKEN`.
4. Optional Companies House key.
5. Deploy + `acelune.com` email.
6. Post-deploy smoke (signup, reset, $29 payment + refund).
7. Legal review.
8. Confirm Growth lead limits.
9. To turn proxy rotation on: run `python sqlfix_latest/tools/proxyfinder.py update`, then `serve` or `export`, and set `PROXY_POOL_URL` or `PROXY_POOL_FILE` (keep :8099 private).

## Known limits

- SearXNG is free/best-effort (DuckDuckGo CAPTCHA risk).
- Many lane sites returned nothing with common city URLs.
- Yellow Pages is paced; proxy helps when the pool is running.
- Restaurant orders rarely have a named person.
- Full Claygent-style AI research, multi-inbox warmup, and HubSpot-level CRM polish are future phases.
