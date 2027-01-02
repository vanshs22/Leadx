# Handoff: Acelune (LeadX)

Date: 2 January 2027. Customer domains through Amazon SES are built and tested with fakes. Nothing is sent through real
AWS yet.

## Start the next session with this

> Read `HANDOFF.md` in the repository root. Help me set up Amazon SES with "Customers' own domains through your SES" in
> `sqlfix_latest/docs/OUTREACH_DAILY_TARGET.md`, then run its last step with my own domain. Do not change the live
> database or send email to a real person without asking me.

## Where things are

- Branch `claude/cool-franklin-po63qn`, **not merged** into `main`. This branch has no pull request. Pull requests #1, #4 and #6 are open on other branches.
- App: `sqlfix_latest/` (FastAPI, worker, Supabase Postgres). Portal: `sqlfix_latest/lead-crm-portal/` (Next.js).
- Zip of the app: `leadx-code.zip` in the root. The other zips in the root are older copies.
- `STATUS.md` is the short project status. `git log` is the full record.
- Live Supabase project: migrations up to `20261231000900_leadx_booking_confirm.sql` are applied. The app is
  **not deployed** anywhere.

## Run the checks

From `sqlfix_latest/`:

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check app services tests && pytest -q
(cd lead-crm-portal && npm ci && npx tsc --noEmit && npm run build)
```

Browser journeys need the local stack. Setup is in `scripts/local_stack/README.md`. Then:

```bash
PLACES_FIXTURE=1 PUBLIC_APP_URL=http://127.0.0.1:3000 PYTHONPATH=$PWD WITH_PORTAL=1 \
  scripts/local_stack/stack.sh bash -c 'python scripts/local_stack/seed_browser.py && node scripts/local_stack/browser_journeys.mjs'
```

## Test results on 2 January 2027

- Local: `ruff`, the tests (`tests/rig` runs in CI, not in the local run), the portal type check, and the migration,
  row-security, schema, plan and release check scripts pass.
- Browser journeys: 47 of 47 passed on a fresh local copy, one of them new: add a domain, prove it, send a test, remove
  it. After that run only one line changed (the Deliverability box reloads when the domain changes); the type check
  passes with it.
- GitHub CI: **`dependency-audit` fails** on `orjson 3.13.0`. 3.13.0 is the newest release and no fixed one exists
  ([OSV](https://osv.dev/list?ecosystem=PyPI&q=orjson)), so it cannot be upgraded yet. The app does not import it;
  `scrapling` and `fpgen` need it. Check for a new release before deploying. The check was not silenced.

## What is only tested with fakes

No real Amazon SES send, bounce, reply or S3 read. No deployed server. No real paid search, data or proxy keys. Email
addresses are not checked against a real mailbox.

## Customer domains through Amazon SES: what was built

- A customer adds a domain in Settings, Email & domain: three DKIM records and one TXT record that only their
  workspace gets. Owners and admins only.
- Each workspace sends under its own SES tenant, with `SES_CONFIGURATION_SET`. The domain page stays closed until that,
  `REPLY_DOMAIN` and the SNS topic are set.
- Replies stop the follow-ups and appear in the CRM; a copy goes to the customer. "STOP" and "do not email me" are
  opt-outs. Large replies are read from `SES_INBOUND_BUCKET`.
- A security review of the domain proof and incoming mail found 7 problems. Fixed: a removed proof kept verifying;
  anyone could make the app forward mail; a failed delivery was dropped; no loop header.
- Also fixed on the way: "Connect domain" never worked in a browser (no CSRF token), and SPF and DMARC were looked up
  on the wrong name for senders written as `Name <address>`.

### Known limits

- Someone who has a message we sent can forge a reply to it that opts that recipient out.
- An owner or admin can register any domain as an identity in your SES account before proving it; it cannot send.
- A domain whose records were removed is noticed only when that workspace presses Check or Save, or when another
  workspace proves the same domain.
- The per-domain `daily_limit` column defaults to 500 (the slow start in `send_policy.py` still applies).
- On a phone, the DNS table scrolls sideways inside its box; "Copy all for my web person" copies everything.

**Risk the owner accepted:** customers' cold mail goes through one AWS account. AWS
[does not allow unsolicited mail](https://aws.amazon.com/aup/) and can suspend the whole account for one customer,
which stops every customer and the owner's own outreach.

## What only the owner can do

- AWS account: the setup steps in `docs/OUTREACH_DAILY_TARGET.md`, including production access.
- A second domain for your own outreach.
- Stripe: create the live price ids (`docs/STRIPE_SETUP.md`).
- A search key with credit (`SERPER_API_KEY`); optional Companies House and Socrata keys.
- Deploy (`docs/DEPLOY.md`), then one real sign-up, password reset and payment.
- Legal review of the terms and pages.

## Worth knowing before selling

- Autopilot for the "lead lists and sales tools" offer finds very few buyers: of 162 agency websites in New York, New
  Jersey and Pennsylvania, 97 could be read and 1 showed they were hiring for sales. Send the first emails by hand.
- No real customer has used it yet.
