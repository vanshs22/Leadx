# Pre-deploy test and security check (24 December 2026)

**Verdict: go for a small paid pilot, after the "Needs you" items. Not yet proven for 1,000 customers or real money.**
This is not a certified penetration test.

## Fixed (pushed to `claude/cool-franklin-po63qn`)
| Severity | Problem |
|---|---|
| High | A read-only "viewer" could change data, including auto-approve settings and automations. |
| Medium-high | The unsubscribe page put the link's token into the page as code (script injection). |
| Medium | A connector address could point the server at internal network addresses. |
| Medium | Text from the AI rewrite or a scraped page could run as code in the email editor. |
| Medium | Any member could erase a contact, which also opts them out for every customer. Now admin only. |
| Medium | The paid data lookup had no rate limit. |
| Low | "Check website for changes" read a 5-minute-old copy and could miss a change. |
| Low | Tablet header pushed "Upgrade" off screen; closed phone menu could still take keyboard focus; no favicon. |

`tests/test_route_access.py` now calls every route with no login, as another customer and as a viewer.

## Checks run on a local copy of the app
- End-to-end: 84/84. Pipeline with two customers at once: 36/36.
- Browser: 24/24 user journeys, 26/26 public pages, 60 pages walked, 210 layout views (phone, tablet, desktop, light, dark) with no problems.
- Bulk order of 3,000 leads with the worker killed halfway: all passed.
- Load test: 50,000 plus five 5,000 orders all delivered, median batch 0.56 s; health view for 1,500 customers 85 ms.
- `ruff`, `tsc`, portal build: pass. Full `pytest`: passed (serial run).
- Scanners: `npm audit` 0; `gitleaks` over all history found only test placeholders; `bandit` and `semgrep` showed nothing else exploitable.
- Live database (read only): signed-out and signed-in visitors have no rights on any table. Advisors: no errors.

## Open
- **`orjson` 3.13.0** has four advisories and no newer release. This keeps the `dependency-audit` check on GitHub red. Retry weekly.
- Live database warnings: 31 functions without a fixed `search_path`; `pg_trgm` in the `public` schema; four helper functions callable over the API (they only answer about the caller).
- One `release_gate` line fails because it reads the development compose file. The production file is correct.
- One test (`test_sqlite_run_payload_and_board_counts_match`) can fail when test groups run in parallel. It passes alone and in the serial run.
- GoHighLevel webhooks are signature-checked but have no timestamp, so an old message could be replayed.
- AI email writing does not mark scraped text as untrusted everywhere. Keep campaign auto-send off.

## Needs you
1. Before launch: switch off the test admin accounts in the live database and apply `20261228000100_leadx_crypto_payments.sql`. Right after the new version starts, apply `20261229000100_leadx_starter_verified_300.sql` (the old version would write 100 again), and create new Stripe and Razorpay prices for Growth and Agency (`docs/STRIPE_SETUP.md`, step 1).
2. Turn on **leaked password protection** in Supabase (needs the Pro plan).
3. Deploy: `docs/DEPLOY.md`.
4. Before adding crypto keys, ask a chartered accountant whether your business may take crypto.

## Update, 25 December 2026
- Agency sub-accounts: client quota **is** subtracted from the agency (`20261225000100`); the earlier note was out of date.
- Added: lead bank, Stripe lead packs, crypto payments, refund page, ARM build check, server settings script.
- Still open: a crypto payment and a card activation processed at the same instant can leave the card in charge. A crypto payment whose first message is lost after the payer switched coin must be resent from the NOWPayments dashboard.

## Not tested (no real accounts or server)
Real Supabase login and email confirmation, real AI providers, real email sending and bounces, real Stripe payments, real CRM sync, a real server under load, DNS rebinding.
