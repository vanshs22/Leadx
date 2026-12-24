# Going live

Do every step on **staging** first: the same setup on a second Supabase project, with test payment keys. Then repeat for production.

## 1. Server
At least 4 cores and 16 GB of memory, 60 GB of disk, Docker with Compose, ports 80 and 443 open. On an ARM processor (Oracle Ampere), build the image once before promising a date: it was only built on x86 so far.

## 2. Settings
Keep them in one file outside the repository, readable by its owner only (`/etc/leadx/production.env`).
- Required: `docker compose --env-file /etc/leadx/production.env -f docker-compose.production.yml config -q` names each one that is missing.
- Optional (payments, email, sign-in with Google, AI, paid data): `.env.example` explains them. Write only the lines you use. A line with nothing after `=` counts as set to empty.
- Domain `acelune.com`: set `NEXT_PUBLIC_APP_URL` and `APP_PUBLIC_URL` to `https://acelune.com`, `CORS_ORIGINS` to `https://acelune.com,https://www.acelune.com`, and point the domain's DNS at the server. Create the mailboxes `support@acelune.com` and `security@acelune.com` first: the public pages show them.
- Sign-up needs an email service: without one, nobody receives a confirmation code.
- Caddy must be the first computer that visitors reach. With another proxy in front (for example Cloudflare's orange cloud), all visitors look like that proxy and share one rate limit; then Caddy must be told to trust it.

## 3. Database
Apply the files in `supabase/migrations/` in order (`SETUP.md`), then run `python scripts/verify_runtime_schema.py`. Files only add things, so apply them before the new version goes live.

## 4. Deploy and go back
`LEADX_ENV_FILE=/etc/leadx/production.env deploy/deploy.sh <commit>` builds, starts and waits until everything is healthy. If it does not get healthy, the script puts the previous version back. `WORKERS=4` starts more workers. To go back later, deploy the earlier commit.

## 5. Watch
- **Errors:** set `ERROR_REPORT_DSN` to a Sentry or GlitchTip project. Only the type of an error and its place in the code are sent. Errors in the browser are not reported.
- **Is it up:** set the repository variable `LEADX_PUBLIC_URL`. GitHub then asks the site every 10 minutes and emails when it does not answer. GitHub can start these runs late, so add a dedicated uptime service once customers pay.
- **Backups:** Supabase Pro makes daily ones. `deploy/backup.sh` makes a second one every night on another computer; it holds personal data, so that disk must be encrypted. Run `deploy/restore_test.sh` once before launch and then every month.

## 6. Check with real services, one of each
A signup email, a login, one AI call, one mailbox send and reply, one test payment and refund, one CRM push. Then `scripts/cross_tenant_smoke.py`, `scripts/run_production_gate.py` and the browser journeys against staging. Check 200 delivered leads by hand in 4 industries: at least 90% open and matching, bounces under 2%.

## 7. Open in steps
`LEADX_MAX_WORKSPACES=5`, then `25`, then remove the line. Client workspaces of agencies do not count. Take the next step only when Admin > Health shows no failed jobs, few bad leads and nobody waiting for a first lead.

## Support
Admin > Clients > a client > **View as customer** opens their portal read-only for 30 minutes. The reason is kept.
