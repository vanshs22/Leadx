# Going live

Do every step on **staging** first: the same setup on a second Supabase project, with test payment keys. Then repeat for production.

## 1. Server (Oracle Ampere or any Linux)
4 OCPU, 16 GB of memory or more, 60 GB of disk, Ubuntu. Open ports 80 and 443 **twice**: in the Oracle security list (Networking > your subnet > Security List) and on the server:
```
sudo iptables -I INPUT -p tcp --dport 80 -j ACCEPT && sudo iptables -I INPUT -p tcp --dport 443 -j ACCEPT && sudo netfilter-persistent save
curl -fsSL https://get.docker.com | sudo sh
sudo apt-get install -y git openssl
git clone <your repository address> acelune && cd acelune/sqlfix_latest
```

## 2. Domain
Add DNS `A` records for `acelune.com` and `www` with the server's public address. Caddy gets the HTTPS certificate by itself; `www` is sent to the main address. With Cloudflare keep the cloud **grey**: otherwise every visitor shares one rate limit.

## 3. Email
In Resend add `acelune.com`, copy its DNS records, wait until it says verified, create an API key. Also create the mailboxes `support@acelune.com` and `security@acelune.com` (Resend only sends): the public pages show them.

## 4. Supabase
- Database: apply the files in `supabase/migrations/` in order (`SETUP.md`). Files only add things, so apply them before the new version goes live.
- Authentication > URL Configuration: Site URL `https://acelune.com`, redirect URL `https://acelune.com/reset-password`.
- Authentication > Sign In / Providers > Email: turn **Confirm email ON**. Sign-up needs no other setting: the server creates the account after the customer enters the code that it sends through Resend (`RESEND_API_KEY`, `RESEND_FROM`). With Confirm email OFF anyone can register an address they do not own through Supabase directly and then claim an invite sent to it. Check it: `curl -s -H "apikey: <anon key>" https://<project>.supabase.co/auth/v1/settings` must show `"mailer_autoconfirm":false`.
- If Confirm email was ever OFF, review Authentication > Users and delete accounts you do not recognise: Supabase marked them confirmed without proof.
- Authentication > SMTP Settings: host `smtp.resend.com`, port `465`, user `resend`, password your Resend key, sender `no-reply@acelune.com`. Without this, password reset emails do not arrive reliably.
- First admin: Authentication > Users > Add user (your own address, a long password, "auto confirm"), then in the SQL editor:
```
insert into platform_admins(user_id, email, role, active)
select id, email, 'super_admin', true from auth.users where email = 'you@example.com';
```
- Use a project that has no test accounts, or switch them off first (`active = false` in `platform_admins`).

## 5. Settings
```
sudo deploy/setup_env.sh            # writes /etc/leadx/production.env with generated secrets
sudo nano /etc/leadx/production.env # fill in Supabase, Resend, Serper and your legal details
sudo docker compose --env-file /etc/leadx/production.env -f docker-compose.production.yml config -q   # names anything missing
```
Never put these values in the repository or in a chat. Keep a copy of the file somewhere safe. `.env.example` explains every optional setting. A line with nothing after `=` counts as set to empty.

Also set these when you use the feature:

- `LEADX_HTTP_UA`: your contact, for example `Acelune/1.0 (you@your-domain)`. The free map service refuses callers it cannot identify.
- `PUBLIC_APP_URL` and `FRONTEND_URL`: your website address, written by `setup_env.sh`. Booking, website form and referral links are built from it. On a settings file made earlier, add both.
- Google or Microsoft sign-in (mail and calendar): the app's client ID and secret, and as redirect address `https://<your-site>/backend/crm/integrations/oauth/<provider>/callback`, where `<provider>` is `gmail`, `google_calendar`, `outlook` or `microsoft_calendar`. It must be on your website's domain.

## 6. Payments (test keys first)
`docs/RAZORPAY_SETUP.md` (India), `docs/STRIPE_SETUP.md` (cards abroad), `docs/CRYPTO_SETUP.md` (crypto). Webhook addresses all start with `https://acelune.com/backend/billing/webhook`. Prices in each dashboard must match the pricing page. In NOWPayments keep **underpayment tolerance off**, or short payments count as paid. Ask Razorpay and Stripe in writing whether they accept selling business contact data.

## 7. Deploy and go back
```
sudo LEADX_ENV_FILE=/etc/leadx/production.env deploy/deploy.sh <commit>
curl -fsS https://acelune.com/backend/health/ready
```
It builds (first time takes a while), starts and waits until everything is healthy. If it does not get healthy, it puts the previous version back. `WORKERS=4` starts more workers. To go back later, deploy the earlier commit.

## 8. Watch
- **Errors:** set `ERROR_REPORT_DSN` to a Sentry or GlitchTip project. Only the type of an error and its place in the code are sent. Errors in the browser are not reported.
- **Is it up:** set the repository variable `LEADX_PUBLIC_URL`. GitHub then asks the site every 10 minutes and emails when it does not answer. GitHub can start these runs late, so add a dedicated uptime service once customers pay.
- **Backups:** Supabase Pro makes daily ones. `deploy/backup.sh` makes a second one every night on another computer; it holds personal data, so that disk must be encrypted. Run `deploy/restore_test.sh` once before launch and then every month.

## 9. Check with real services, one of each
A signup email, a login, a password reset, a lead order, one AI call, one mailbox send with its unsubscribe link and a reply, a test payment on each method you switched on, one card refund, one CRM push. Then `scripts/cross_tenant_smoke.py`, `scripts/run_production_gate.py` and the browser journeys against staging. Check 200 delivered leads by hand in 4 industries: at least 90% open and matching, bounces under 2%.

## 10. Open in steps
`LEADX_MAX_WORKSPACES=5`, then `25`, then remove the line. Client workspaces of agencies do not count. Take the next step only when Admin > Health shows no failed jobs, few bad leads and nobody waiting for a first lead.

## Support
Admin > Clients > a client > **View as customer** opens their portal read-only for 30 minutes. The reason is kept.
