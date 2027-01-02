# Daily lead target and AI outreach

What it does once a campaign is active:

1. Each day the worker runs discovery for the campaign's ICP until the **daily lead target** (50, 100, 500 or a custom number) is met. Each run asks only for the shortfall, re-runs every `CAMPAIGN_RETICK_MINUTES` (15) while it is still finding leads, and stops until the next day once the target is met. If a run finds nothing, it waits `schedule_hours` before trying again.
2. New leads with a `valid` or `probable` email are enrolled in the campaign sequence. Other leads are never emailed.
3. OpenAI (`OPENAI_API_KEY`, `OPENAI_MODEL`, default `gpt-4o-mini`) writes each email. It may use only the lead's own data and your product description. It must not invent facts. The tokens used and the estimated cost go to the economic ledger (`event_type=provider_usage`, `unit=usd_cents`, `source_type=ai_copy`).
4. **Approval mode is on by default.** Drafts appear under the campaign on the Autonomous growth page. Approve or Reject each one. Turn on "Auto-send AI emails" only after you trust the drafts.
5. Sending rules: at most 3 follow-ups, at least 3 days apart. Recipients are emailed only during business hours in their own timezone, with a random gap between sends. Each mailbox sends at most 30 emails a day by default (`SMTP_DAILY_LIMIT`, `DOMAIN_DAILY_CAP`). Every email carries your sender name, your postal address, an unsubscribe link, and the `List-Unsubscribe` and `List-Unsubscribe-Post: List-Unsubscribe=One-Click` headers.
6. Stop rules: when a lead replies, the sequence stops and you get a notification (in-app, plus Telegram if that is your delivery channel). If the reply asks to be removed ("unsubscribe", "remove me", "stop emailing me"), or the email bounces, or the recipient clicks unsubscribe, the address goes on the global opt-out list and is never emailed again by any campaign.
7. EU and UK recipients are skipped unless you untick "Exclude EU/UK recipients" and write your lawful basis.

Only your own workspace (the internal one made under Admin, Prospecting) sends through the server's `SMTP_*` mailbox. Every other workspace connects its own mailbox in Settings.

## Your own outreach through Amazon SES

AWS [does not allow unsolicited mail](https://aws.amazon.com/aup/) and may refuse or suspend the account. A mailbox from another provider goes in the same `SMTP_*` settings with no code change.

1. Buy a second domain, close to your brand, so that complaints never touch your main one. In SES, verify it with Easy DKIM.
2. [Ask for production access](https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html) and describe truthfully who you write to, how they opt out and how you handle bounces. Until it is granted, SES delivers only to addresses you have verified.
3. In SES, SMTP settings, create SMTP credentials. Set `SMTP_HOST=email-smtp.<region>.amazonaws.com`, `SMTP_PORT=587`, `SMTP_USER`, `SMTP_PASSWORD` and `SMTP_FROM`. Start with `SMTP_DAILY_LIMIT=10` and `DOMAIN_DAILY_CAP=10`, and raise both to 30 after two weeks. This SMTP mailbox is for your own workspace only.
4. Make one SNS topic and set `SES_SNS_TOPIC_ARN` to it. Send the domain's bounce and complaint notifications to it, and subscribe `https://<your site>/backend/crm/webhooks/ses-events`. Hard bounces and complaints are then blocked for good.
5. For replies, set `REPLY_DOMAIN` to a subdomain, point its MX record at SES receiving (only some regions have it), and add a receipt rule that publishes to the same topic with the message included, encoded as UTF-8. Subscribe `https://<your site>/backend/crm/webhooks/ses-inbound`. A reply then stops the sequence.
6. Send to your own address first: check it arrives, unsubscribe works, your reply shows on the Replies page, and the follow-up lands in the same thread.

## Customers' own domains through your SES

A customer enters a domain in Settings, Email & domain, adds four DNS records and sends from their own address. Their cold mail goes through **your** AWS account, so AWS can suspend it for everyone. Each customer has a separate SES tenant, so AWS can pause one bad sender, and the app pauses a sender with too many bounces or complaints.

All steps are in one AWS region that offers SES email receiving.

1. Ask for [production access](https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html). Say that your customers send business mail from their own verified domains, and how they opt out.
2. Make an IAM user for the app with `ses:SendEmail`, `ses:GetAccount`, `ses:CreateEmailIdentity`, `ses:GetEmailIdentity`, `ses:CreateTenant`, `ses:CreateTenantResourceAssociation` and `s3:GetObject` on the bucket of step 5 only. Put its key in `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, and set `AWS_REGION`.
3. Make one SNS topic (Standard) and set `SES_SNS_TOPIC_ARN` to it. Subscribe both `https://<your site>/backend/crm/webhooks/ses-events` and `https://<your site>/backend/crm/webhooks/ses-inbound` with HTTPS and raw message delivery off. The app confirms both subscriptions itself, so it must be running.
4. Make a configuration set, set `SES_CONFIGURATION_SET` to its name, and give it an SNS event destination on that topic for bounces, complaints and deliveries.
5. Make a private S3 bucket and set `SES_INBOUND_BUCKET` to its name. Add the [bucket policy that lets SES write to it](https://docs.aws.amazon.com/ses/latest/dg/receiving-email-permissions.html), and a lifecycle rule that deletes objects after 30 days.
6. Set `REPLY_DOMAIN` to a subdomain of yours, such as `reply.yoursite.com`. Verify it in SES and point its MX record at `inbound-smtp.<region>.amazonaws.com`. Add an active receipt rule for it with one action: deliver to the S3 bucket, and notify the SNS topic of step 3.
7. Restart the API and worker. Until `SES_CONFIGURATION_SET`, `REPLY_DOMAIN` and `SES_SNS_TOPIC_ARN` are all set, no customer domain can be connected or used.
8. Test with a domain of your own: connect it, send the test mail, send a short sequence to your own second address, and reply `STOP`. The reply must appear on the Replies page, a copy must arrive, and no follow-up must be sent.

Replies are copied to the customer through Resend when `RESEND_API_KEY` is set, and through SES otherwise.

## Upgrade note: lower default send caps

The default daily send cap fell from 200 (`SMTP_DAILY_LIMIT`) and 300 (`DOMAIN_DAILY_CAP`) to **30** each. It applies to every existing deployment, not only new mailboxes. To keep the old volume, set both variables explicitly in `.env` before deploying.

## Reply and bounce polling (IMAP)

Only hard bounces (`Action: failed` with `Status: 5.x.x`) that quote a Message-ID we sent to that same address add a global opt-out. Delay notices, soft failures and read receipts are ignored. Mail that matches no send is marked read so unrelated unread mail cannot block the poller. A reply whose handling fails stays unread and is retried.

## Known limits

- EU/UK exclusion uses the lead's country (code or full name). If the country is unknown it checks only the email domain's country suffix, so a `.com` business in the EU is not excluded.
- Pending AI drafts have no expiry or alert. Review them regularly, or leave "Auto-send AI emails" off and pause the campaign if the queue grows.

## Setup (PowerShell)

Run each line on its own.

```powershell
cd C:\path\to\Leadx\sqlfix_latest
git pull
notepad .env
```

Set these values in `.env`. Never commit this file.

```
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o-mini
SMTP_HOST=smtp.yourprovider.com
SMTP_PORT=587
SMTP_USER=you@yourdomain.com
SMTP_PASSWORD=app-password
SMTP_TLS=1
SMTP_FROM=Your Name <you@yourdomain.com>
EMAIL_PROVIDER=smtp
SMTP_DAILY_LIMIT=30
SENDER_NAME=Your Company
SENDER_POSTAL_ADDRESS=Street, City, State ZIP, Country
PRODUCT_DESCRIPTION=One or two plain sentences about what you sell and to whom
UNSUBSCRIBE_SECRET=<random string of 32+ characters>
PUBLIC_API_URL=https://your-public-api-url
IMAP_HOST=imap.yourprovider.com
IMAP_PORT=993
IMAP_USER=you@yourdomain.com
IMAP_PASSWORD=app-password
IMAP_FOLDER=INBOX
```

`PUBLIC_API_URL` must be reachable from the internet, or unsubscribe links will not work.

Apply the new migration in the Supabase SQL editor. Open each file, paste it, and run it. Apply any you have not run yet, in this order:

1. `supabase/migrations/20261120000100_leadx_outreach_guardrails.sql`

Rebuild and start:

```powershell
docker compose up --build -d
docker compose logs -f worker
```

## In the portal

1. Open **Admin, Autonomous growth**.
2. Fill in **Sender identity**: name, postal address, and what you sell. Click **Save sender profile**. Nothing is sent while any of these is empty.
3. Create a campaign: choose an ICP, click 50, 100 or 500 for the daily lead target, and leave "Auto-send AI emails" off.
4. Click **Activate**. Drafts start appearing under the campaign. Approve the good ones.
5. Read replies on the Replies page. The notification bell shows each new reply.

## What was only tested with mocks

OpenAI, SMTP, SES, SNS, S3, Resend, Brevo, IMAP and Supabase were not called for real. Tests use fakes for each of them (`tests/test_outreach_daily_target.py`). Send one email to yourself in approval mode before you turn on auto-send.
