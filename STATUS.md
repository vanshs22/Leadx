# Acelune (LeadX): where the project stands

Date: 26 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`. Zip of that folder: `leadx-code.zip`.

## Done

- **Lead discovery:** one route list used by every order path, 1,000 site lanes and 1,230 catalog lanes, map data,
  public registries, and a lead bank that reuses saved leads. Orders of 500 to 50,000 leads run in the background.
- **Enrichment:** one waterfall for email, phone, owner name, title and team. Duplicate checks and scoring.
- **Discovery without a search key:** directory town pages (Superpages, Dexknows, Yellow Pages, Hotfrog) for US orders
  that name a city; whole-state orders read the 5 biggest towns. Only pages the sites' `robots.txt` allows.
- **SearXNG** is part of the production setup, with the Google-backed engines removed.
- **Optional proxy system (PR #5 reconciled):** `sqlfix_latest/tools/proxyfinder.py` + `app/integrations/prod/proxy_pool.py`.
  Rotates clean proxies for directory pages, public SearXNG URLs, and site/enrichment fetches **only when**
  `PROXY_POOL_URL` or `PROXY_POOL_FILE` is set. Empty keeps the existing direct request path. Bad proxies are cooled down.
  Internal hosts, Supabase, payments, and keyed APIs are never proxied. Pytest and LOCAL_VALIDATION_MODE stay direct.
- **Payments:** Stripe, Razorpay and NOWPayments crypto. Prices: Starter $29, Growth $99, Agency $299, Managed $699 a month.
- **Product:** dark theme redesign, Acelune name and logo, bulk order screen, CRM, email, agency and admin pages.
- **Database:** the latest two migrations are applied to the live project (Starter verified limit 300; owner title and team in exports).
- **Deployment:** Oracle ARM setup script and guide (`sqlfix_latest/docs/DEPLOY.md`).

## Tested

On the latest code: all automated tests, lint and the 7 release checks pass (proxy_pool tests included in PR #5: 3663 passed).

Lead quality on real sources, 200 leads each (directory pages only, no search key):

| Order | Phone | Email before / now | Named person before / now | Seconds to deliver |
|---|---|---|---|---|
| Dentists, Texas | 100% | 67.5% / 67.5% | 100% / 100% | 54 / 151 |
| Plumbers, Washington | 100% | 51% / 50.5% | 62.5% / 63.5% | 106 / 157 |
| Restaurants, New York | 100% | 72% / 72% | 4.5% / 5% | 48 / 196 |
| Dentists, London | 100% | 81% / 81% | 51.5% / 53% | 82 / 81 |

Duplicates ≤0.5%. Website match ~91–94%. Directory pages added only 4–9 incremental leads on large state orders.

## Competitive positioning

| Need | Apollo | Clay | Instantly | HubSpot | Acelune |
|---|---|---|---|---|---|
| Discovery without big paid DB | Credit-gated | Orchestrates 200+ paid | SuperSearch credits | Inbound focus | Free maps + directories + registries + lead bank, optional proxy rotation |
| Enrichment | Credits | Waterfall + Claygent | Credits | Partner data | Built-in waterfall + owner/team |
| Outreach | Sequences | Basic | Best multi-inbox | Full suite | Sequences + deliverability gates |
| Pricing | $49–119/seat + credits | $185–495+ | $47+ + credits | Free→$800+ | Flat $29–699, high volume |
| Autonomy | Filters | Tables | Campaigns | CRM | Background bulk orders + scoring + CRM in one |

## Left to do (needs keys or your input)

1. Create the Stripe prices (8 `STRIPE_PRICE_*` settings), following `sqlfix_latest/docs/STRIPE_SETUP.md`.
2. State-wide orders currently skip the full directory crawl unless `LEADX_FORCE_DIRECTORIES=1` (`LEADX_DIRECTORY_ON_SHORTFALL`, default 1). Confirm that policy.
3. Put a search key with credit (`SERPER_API_KEY`) on the server.
4. Create a data.transportation.gov app token (`SOCRATA_APP_TOKEN`).
5. Optional: a Companies House API key for more UK data.
6. Deploy on the server, and set up sending email with the acelune.com domain.
7. After deploying: one real sign-up, one password reset, one real $29 payment (then refund).
8. Legal review of the terms and pages before selling.
9. Confirm which lead limit existing Growth workspaces should have.
10. To turn proxy rotation on: run `python sqlfix_latest/tools/proxyfinder.py update`, then `serve` or `export`, and set `PROXY_POOL_URL` or `PROXY_POOL_FILE` (keep :8099 private).

## Decisions made

- **State-wide / large geo orders:** directories run only when map coverage is short (or `LEADX_FORCE_DIRECTORIES=1`). Controlled by `LEADX_DIRECTORY_ON_SHORTFALL` (default 1).
- Proxy rotation stays off until `PROXY_POOL_URL` or `PROXY_POOL_FILE` is set.

## Known limits

- SearXNG is a free extra (DuckDuckGo CAPTCHA risk). Paid Serper is the reliable path.
- Many of the 241 tried lane sites returned nothing with common city URLs.
- Yellow Pages is paced; optional proxy rotation helps when the pool is running.
- Restaurant orders rarely carry a named person.
- Proxy rotation is off by default. Docker SearXNG stays direct.
