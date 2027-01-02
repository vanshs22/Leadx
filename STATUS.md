# Acelune (LeadX): where the project stands

**Start with [HANDOFF.md](HANDOFF.md)** (2 January 2027). It is newer than the rest of this page.

Since 29 December: customers can send from their own domain through Amazon SES, with follow-ups, replies, opt-outs,
bounces and complaints. Tested with fakes only; no real AWS send yet.

Date: 29 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`. Zip of that folder: `leadx-code.zip`. The other zips in the repository root are older copies.

## Done

- **Lead discovery:** one route list used by every order path, 1,000 site lanes and 1,230 catalog lanes, map data,
  public registries, and a lead bank that reuses saved leads. Orders of 500 to 50,000 leads run in the background.
- **Enrichment:** one waterfall for email, phone, owner name, title and team. Duplicate checks and scoring.
- **Discovery without a search key:** directory town pages (Superpages, Dexknows, Yellow Pages, Hotfrog) for US orders
  that name a city; whole-state orders read the 5 biggest towns. Only pages the sites' `robots.txt` allows.
- **Optional paid proxy** for directory pages: your gateway URL (`LEADX_DIRECTORY_PROXY`) or a Geonix key (`GEONIX_API_KEY`).
- **SearXNG** is part of the production setup, with the Google-backed engines removed.
- **Payments:** Stripe, Razorpay and NOWPayments crypto. Prices: Starter $29, Growth $99, Agency $299, Managed $699 a month.
- **Product:** dark theme redesign, Acelune name and logo, bulk order screen, CRM, email, agency and admin pages.
- **Database:** the latest two migrations are applied to the live project (Starter verified limit 300; owner title and team in exports).
- **Deployment:** Oracle ARM setup script and guide (`sqlfix_latest/docs/DEPLOY.md`).
- **Added by you, not used by the app yet:** waterfall planner, vertical packs, sample leads, research notes,
  deliverability, cost transparency and CRM polish modules.
- **Speed:** first leads of a 200-lead US order arrive in 17 to 42 seconds (was about 96 to 99 seconds).
- **Audit fixes:** mail server certificates are checked before a password is sent; the billing return address is limited
  to our site; a website closed by `robots.txt` is not read; quoted customers are no longer named as owners.
- **Removed:** the free public proxy finder, its auto-start and the proxy pool that fed discovery.

## Tested

On the latest code, on a local copy with stand-in payment and email services: all automated tests and lint, the order
pipeline run (36 of 36), the program interface run (90 of 90), a load test with 1,000 made-up customers (69,500 leads
delivered in 63 seconds) and the ranking test. 8 release checks pass; `security_release_gate.py` scores 33 of 34 because
it reads the development `docker-compose.yml`.

Browser checks ran before the last three fixes (robots, mail certificates, owner names): 38 of 38 customer steps,
27 of 27 public-page steps and 246 screen-size checks.

Lead quality on real free sources, without a search key:

| Order | Leads | Phone | Email | Named person |
|---|---|---|---|---|
| Dentists, Texas | 200 | 100% | 67.5% | 100% |
| Plumbers, Washington | 200 | 100% | 50.5% | 63.5% |
| Restaurants, New York | 200 | 100% | 72% | 5% |
| Dentists, London | 200 | 100% | 81% | 53% |
| Marketing agencies, London | 100 | 99% | 77% | about 21% |
| Software firms, Austin | 100 | 100% | 79% | about 25% |

In the two business-to-business orders most emails were shared inboxes (info@, hello@). The businesses' own sites
confirmed 26 of 38 checkable leads there, against 77 of 85 in the local-business orders.

## Left to do

1. Create the Stripe prices (8 `STRIPE_PRICE_*` settings), following `sqlfix_latest/docs/STRIPE_SETUP.md`.
2. Decide whether state-wide orders should read directory pages only when map data runs short (faster delivery).
3. Put a search key with credit (`SERPER_API_KEY`) on the server.
4. Create a data.transportation.gov app token (`SOCRATA_APP_TOKEN`). Without it trucking data was refused in testing.
5. Optional: a Companies House API key for more UK data.
6. Deploy on the server, and set up sending email with the acelune.com domain.
7. After deploying: one real sign-up, one password reset, one real $29 payment (then refund).
8. Legal review of the terms and pages before selling.
9. Confirm which lead limit existing Growth workspaces should have.
10. Get outgoing port 25 opened on the server, or add an email checker key. Without one, only the email's domain is checked.
11. Run a few orders for each market so the free sample page is not empty.
12. Make the repository private, change the admin password shared in chat, turn on leaked-password protection in Supabase.

## Known limits

- Full data export, erasing a contact and closing a workspace have no button in the app: do them on request.
- The pricing page says Enterprise plans are available, but there is no enterprise plan.

- The Geonix connection has not been run with a real key. Its username format, host and port are not in its public
  docs: compare them with your Geonix dashboard.
- SearXNG is a free extra, not something to rely on: DuckDuckGo is its only working engine and it showed a CAPTCHA
  after a few dozen test searches. Without a paid search key the site lanes find little.
- SearXNG has not been run on the real server yet.
- Of 241 lane sites tried with common city page addresses, only Hotfrog and an Australian Yellow Pages gave
  businesses (Superpages, Dexknows and Yellow Pages US were set up separately). The admin route page does not yet
  say why each of the others gives nothing.
- Yellow Pages refused requests after about two dozen quick ones, so it is now read slowly.
- Restaurant orders rarely carry a named person.
