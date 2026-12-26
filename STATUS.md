# Acelune (LeadX): where the project stands

Date: 26 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`. Zip of that folder: `leadx-code.zip`.

## Done

- **Lead discovery:** one route list, 1,000 site lanes + 1,230 catalog lanes, maps, public registries, lead bank. Background orders of 500–50,000 leads.
- **Enrichment:** waterfall for email, phone, owner name, title and team. Duplicate checks and scoring.
- **Directory discovery:** town category pages (Superpages, Dexknows, Yellow Pages, Hotfrog) with robots.txt respect and rate limiting.
- **Proxy system (now wired in):** `sqlfix_latest/tools/proxyfinder.py` + `app/services/proxy_client.py`. Directory fetches (`directory_discovery.py`) now rotate through the local proxy pool by default (`LEADX_USE_PROXY_POOL=1`) to reduce rate-limits and CAPTCHAs. Static `LEADX_DIRECTORY_PROXY` still works as override.
- **SearXNG** in production compose (Google engines removed).
- **Payments:** Stripe, Razorpay, NOWPayments. Pricing: Starter $29, Growth $99, Agency $299, Managed $699/mo.
- **Product:** dark theme, Acelune branding, bulk order screen, CRM, email sequences, agency and admin pages.
- **Database:** latest migrations applied (Starter verified limit 300; owner title/team in exports).
- **Deployment:** Oracle ARM guide in `sqlfix_latest/docs/DEPLOY.md`.

## Tested

Automated tests, lint and the 7 release checks pass on the latest code.

Quality run (200 leads each, directory pages only, no search key):

| Order | Phone | Email before / now | Named person before / now | Seconds to deliver |
|---|---|---|---|---|
| Dentists, Texas | 100% | 67.5% / 67.5% | 100% / 100% | 54 / 151 |
| Plumbers, Washington | 100% | 51% / 50.5% | 62.5% / 63.5% | 106 / 157 |
| Restaurants, New York | 100% | 72% / 72% | 4.5% / 5% | 48 / 196 |
| Dentists, London | 100% | 81% / 81% | 51.5% / 53% | 82 / 81 |

Duplicates ≤0.5%. Website match ~91–94%. Directory pages added only 4–9 incremental leads on large state orders (maps/registries already filled them) but slowed delivery.

## Competitive positioning (why people can buy this)

| Need | Apollo | Clay | Instantly | HubSpot | Acelune |
|---|---|---|---|---|---|
| Discovery without big paid DB | Credit-gated | Orchestrates 200+ paid | SuperSearch credits | Inbound focus | Free maps + directories + registries + lead bank, proxy-rotated |
| Enrichment | Credits | Waterfall + Claygent | Credits | Partner data | Built-in waterfall + owner/team |
| Outreach | Sequences | Basic | Best multi-inbox | Full suite | Sequences + deliverability gates + unified path |
| Pricing | $49–119/seat + credits | $185–495+ | $47+ + credits | Free→$800+ | Flat $29–699, high volume |
| Autonomy | Filters | Tables | Campaigns | CRM | Background bulk orders + scoring + CRM in one |

Acelune wins for agencies/SMBs that want autonomous multi-source discovery + enrichment + outreach without stacking expensive credit-based tools.

## Left to do (needs keys or your input)

1. Create the 8 Stripe prices (`STRIPE_PRICE_*`) — see `sqlfix_latest/docs/STRIPE_SETUP.md`.
2. Put `SERPER_API_KEY` (with credits) on the server for deeper search lanes.
3. Create `SOCRATA_APP_TOKEN` for trucking data.
4. Optional: Companies House key for more UK data.
5. Deploy + set up `acelune.com` email sending.
6. Post-deploy smoke: real signup, password reset, one $29 payment (then refund).
7. Legal review of terms/pages before selling.
8. Confirm Growth-plan lead limits for existing workspaces.
9. Keep proxy pool refreshed (`python sqlfix_latest/tools/proxyfinder.py update && serve`).

## Decisions made

- **State-wide / large geo orders:** directories run only when map coverage is short (or `LEADX_FORCE_DIRECTORIES=1`). Controlled by `LEADX_DIRECTORY_ON_SHORTFALL` (default 1). This keeps delivery fast on big state orders while still using directories for town-level or shortfall cases.
- Proxy rotation is on by default for directory fetches when the local pool is running.

## Known limits

- SearXNG is free/best-effort (DuckDuckGo CAPTCHA risk); paid Serper is the reliable path.
- Many of the 241 tried lane sites returned nothing with common city URLs; admin diagnostics can be improved further.
- Yellow Pages is paced; proxy rotation helps but free public proxies have high churn.
- Restaurant orders rarely have a named person.
- Full multi-inbox warmup / Claygent-style deep AI research are future phases, not blockers for launch.
