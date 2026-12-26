# Acelune (LeadX): where the project stands

Date: 26 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`. Zip of that folder: `leadx-code.zip`. The other zips in the repository root are older copies.

## Done

- **Lead discovery:** one route list used by every order path, 1,000 site lanes and 1,230 catalog lanes, map data,
  public registries, and a lead bank that reuses saved leads. Orders of 500 to 50,000 leads run in the background.
- **Enrichment:** one waterfall for email, phone, owner name, title and team. Duplicate checks and scoring.
- **Discovery without a search key:** directory town pages (Superpages, Dexknows, Yellow Pages, Hotfrog) for US orders
  that name a city; whole-state orders read the 5 biggest towns. Only pages the sites' `robots.txt` allows.
- **SearXNG** is part of the production setup, with the Google-backed engines removed.
- **Payments:** Stripe, Razorpay and NOWPayments crypto. Prices: Starter $29, Growth $99, Agency $299, Managed $699 a month.
- **Product:** dark theme redesign, Acelune name and logo, bulk order screen, CRM, email, agency and admin pages.
- **Database:** the latest two migrations are applied to the live project (Starter verified limit 300; owner title and team in exports).
- **Deployment:** Oracle ARM setup script and guide (`sqlfix_latest/docs/DEPLOY.md`).

## Tested

On the latest code: all automated tests, lint and the 7 release checks pass.

On the code before the directory and SearXNG change (not rerun since): a 5,000 lead order, the crypto and Razorpay
payment flows, and 38 of 38 browser journeys.

Lead quality on real sources, 200 leads each, also before that change:

| Order | Phone | Email | Named person |
|---|---|---|---|
| Dentists, Texas | 100% | 67.5% | 100% |
| Plumbers, Washington | 100% | 51% | 62.5% |
| Restaurants, New York | 100% | 72% | 4.5% |
| Dentists, London | 100% | 81% | 51.5% |

Duplicates were 0.5% or less. In a checked sample, 77 of 82 readable websites matched the business (94%).
A new run on the latest code was still going when this was written.

## Left to do

1. Create the Stripe prices (8 `STRIPE_PRICE_*` settings), following `sqlfix_latest/docs/STRIPE_SETUP.md`.
2. Finish the quality run on the latest code and compare it with the table above.
3. Put a search key with credit (`SERPER_API_KEY`) on the server.
4. Create a data.transportation.gov app token (`SOCRATA_APP_TOKEN`). Without it trucking data was refused in testing.
5. Optional: a Companies House API key for more UK data.
6. Deploy on the server, and set up sending email with the acelune.com domain.
7. After deploying: one real sign-up, one password reset, one real $29 payment (then refund).
8. Legal review of the terms and pages before selling.
9. Confirm which lead limit existing Growth workspaces should have.

## Known limits

- SearXNG is a free extra, not something to rely on: DuckDuckGo is its only working engine and it showed a CAPTCHA
  after a few dozen test searches. Without a paid search key the site lanes find little.
- SearXNG has not been run on the real server yet.
- Of 241 lane sites tried with common city page addresses, only Hotfrog and an Australian Yellow Pages gave
  businesses (Superpages, Dexknows and Yellow Pages US were set up separately). The admin route page does not yet
  say why each of the others gives nothing.
- Yellow Pages refused requests after about two dozen quick ones, so it is now read slowly.
- Restaurant orders rarely carry a named person.
