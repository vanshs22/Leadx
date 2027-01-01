# Handoff: Acelune (LeadX)

Date: 1 January 2027. Work stopped here on purpose; the next task is written below but **not started**.

## Start the next session with this

> Read `HANDOFF.md` in the repository root. Then do "Next task: customer domains through Amazon SES": write a failing
> test for each listed hole, fix them, and run every check, including the browser journeys. Push to `claude/cool-franklin-po63qn`. Do not change the
> live database or send email to a real person without asking me.

## Where things are

- Branch `claude/cool-franklin-po63qn`, **not merged** into `main`. This branch has no pull request. Pull requests #1, #4 and #6 are open on other branches.
- App: `sqlfix_latest/` (FastAPI, worker, Supabase Postgres). Portal: `sqlfix_latest/lead-crm-portal/` (Next.js).
- Zip of the app: `leadx-code.zip` in the root. The other zips in the root are older copies.
- `STATUS.md` is from 29 December and is older than much of the work. `git log` is the current record.
- Live Supabase project: migrations up to `20261231000900_leadx_booking_confirm.sql` are applied. The app is
  **not deployed** anywhere.

## Run the checks

From `sqlfix_latest/`:

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check app services tests && pytest -q
(cd lead-crm-portal && npm ci && npx tsc --noEmit && npm run build)
```

**To do in the next session:** run the browser journeys again, after `orjson` is upgraded and after each change, and
add a journey for a customer adding a domain.

Browser journeys need the local stack. Setup is in `scripts/local_stack/README.md`. Then:

```bash
PLACES_FIXTURE=1 PUBLIC_APP_URL=http://127.0.0.1:3000 PYTHONPATH=$PWD WITH_PORTAL=1 \
  scripts/local_stack/stack.sh bash -c 'python scripts/local_stack/seed_browser.py && node scripts/local_stack/browser_journeys.mjs'
```

## Test results on 1 January 2027 (commit `0ab3a02`)

- Local: `ruff` and the tests pass (`tests/rig` runs in CI, not in the local run), the portal type check passes, and the
  migration, row-security, schema, plan and release check scripts pass.
- Browser journeys: 46 of 46 passed, on a fresh local copy. **Run them again in the next session** (see below).
- GitHub CI: backend, frontend and both Docker builds pass. **`dependency-audit` fails:** `pip-audit` reports
  `orjson 3.13.0` (PYSEC-2026-4403, 4404, 4405, 4406). Not fixed. Upgrade `orjson` first.

## What is only tested with fakes

No real Amazon SES send, bounce or reply. No deployed server. No real paid search, data or proxy keys. Email
addresses are not checked against a real mailbox.

## Next task: customer domains through Amazon SES

**Goal:** sending, follow-ups, reply reading and opt-out work; a customer adds their domain simply, and the app sends
their mail from their address through the operator's SES account.

**Risk the owner accepted:** customers' cold mail goes through one AWS account. AWS
[does not allow unsolicited mail](https://aws.amazon.com/aup/) and can suspend the whole account for one customer,
which stops every customer and the owner's own outreach.

**What exists:** domain page (`lead-crm-portal/app/(portal)/settings/email/page.tsx`), endpoints
`/crm/{tenant}/email-settings*` in `app/crm/crm_api.py`, `app/integrations/prod/ses_domain.py`, SES send in
`email_outreach.py`, follow-ups in `sequences.py`, replies and opt-out in `inbound_email.py` and `unsubscribe.py`,
bounces and complaints in `ses_events.py`, pause on high bounce or complaint rate in `send_policy.py`.

### Holes found by reading the code

None is fixed, and none is reproduced by a test yet. **This repository is public.** Nothing is deployed, so nobody can
use them today. Make the repository private, or fix hole 1 before deploying.

1. Connecting a domain that is already verified in the AWS account marks it verified for the caller, so one workspace
   can send as another's domain. Any workspace member can do it (`connect_email_domain`, `create_domain_identity`).
2. Customer-domain sends name no configuration set, so bounces and complaints likely never reach the app.
3. A reply of just "STOP" is not an opt-out without an AI key (`_OPTOUT_PATTERNS`).
4. Replies over 150 KB are lost with the SNS receipt action
   ([AWS](https://docs.aws.amazon.com/ses/latest/dg/receiving-email-action-sns.html)).
5. Each SES send first calls `GetAccount`, which AWS rate limits.
6. Without `REPLY_DOMAIN`, follow-ups continue after a reply. An answer sent from the app skips the reply address.

Also seen: the per-domain `daily_limit` column defaults to 500 (the slow start in `send_policy.py` still applies).

### Fixes (approved design)

- Proof of ownership: TXT record `_acelune.<domain>` with a code only that workspace gets (reuse `unsubscribe._sign`
  and `sender_auth._txt`). Verified needs that and SES. Owners and admins only.
- One [SES tenant](https://docs.aws.amazon.com/ses/latest/dg/tenants.html) per customer, so AWS can pause one sender
  ([pricing](https://aws.amazon.com/ses/pricing/)). The pinned `boto3` 1.43.75 supports it. Keep the app's own pause.
- `SES_CONFIGURATION_SET` on every send. The domain page stays closed until it, `REPLY_DOMAIN` and the SNS topic are set.
- Opt-out: count "STOP" and "do not email me"; also block the address written to when the answer comes from another.
- Large replies: read from S3 in `handle_sns_payload`, only from `SES_INBOUND_BUCKET`.
- Answers sent from the app keep the app's reply address. Remove the `GetAccount` call before sending.
- Customer page: domain, sender name and address, where to send reply copies; records with copy buttons and
  found/missing; "Send me a test"; "Remove domain". The customer gets a copy of each reply. Replies arrive at
  `replies+<workspace>@<REPLY_DOMAIN>`, so the customer needs no mail records.
- AWS guide (add to `docs/OUTREACH_DAILY_TARGET.md`, `.env.example`, compose): production access, a key limited to the
  SES calls and one bucket, one configuration set, one SNS topic, a receipt rule that saves to S3 and notifies the
  topic, an MX record on the reply subdomain.

### Done when

Each hole has a test that failed and now passes. One test runs send, follow-up, reply, STOP, unsubscribe click, bounce
and complaint through the real routes. A fake SES (`AWS_ENDPOINT_URL_SESV2`) and a browser journey cover adding a
domain. All checks pass. The domain claim and inbound code get a security review. A real AWS send is checked once the
account exists.

## What only the owner can do

- AWS account: SES production access, and the reply subdomain.
- A second domain for your own outreach.
- Stripe: create the live price ids (`docs/STRIPE_SETUP.md`).
- A search key with credit (`SERPER_API_KEY`); optional Companies House and Socrata keys.
- Deploy (`docs/DEPLOY.md`), then one real sign-up, password reset and payment.
- Legal review of the terms and pages.

## Worth knowing before selling

- Autopilot for the "lead lists and sales tools" offer finds very few buyers: of 162 agency websites in New York, New
  Jersey and Pennsylvania, 97 could be read and 1 showed they were hiring for sales. Send the first emails by hand.
- No real customer has used it yet.
