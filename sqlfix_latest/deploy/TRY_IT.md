Run Acelune with one command

You need Docker (with Compose v2.24 or newer) and your Supabase project. Nothing else to install.

Get three values from Supabase (Project Settings, API): the project URL, the `anon` key and the `service_role` key. `SERPER_API_KEY` is optional but gives much better discovery.

macOS / Linux, from the folder that contains `docker-compose.yml`:

    SUPABASE_URL=https://YOUR-PROJECT.supabase.co SUPABASE_ANON_KEY=YOUR_ANON_KEY SUPABASE_SERVICE_ROLE_KEY=YOUR_SERVICE_ROLE_KEY SERPER_API_KEY=YOUR_SERPER_KEY docker compose up --build

Windows (PowerShell), same folder:

    $env:SUPABASE_URL="https://YOUR-PROJECT.supabase.co"; $env:SUPABASE_ANON_KEY="YOUR_ANON_KEY"; $env:SUPABASE_SERVICE_ROLE_KEY="YOUR_SERVICE_ROLE_KEY"; $env:SERPER_API_KEY="YOUR_SERPER_KEY"; docker compose up --build

Or put those four lines (`NAME=value`) in a file called `.env` next to `docker-compose.yml` and run only `docker compose up --build`.

The first start takes several minutes (it builds the app and the portal). When it finishes, a box like this appears in the output:

    Acelune is running
    Public link (share it):  https://something-random.trycloudflare.com
    Local link:              http://localhost:3000
    Client  (open /login)       client-xxxxxx@leadx-demo.test
    Admin   (open /admin/login) admin-xxxxxx@leadx-demo.test
    Password (both)             ...

Open the public link, sign in with the client login, create a search (industry plus a city) and watch the run. Open `/admin/login` on the same address for the admin side.

What the command does for you
- `setup` checks your credentials and that the database has the schema, and stops with a plain message if not. It also generates the internal secrets once and keeps them in the `leadx-local-durable-data` volume.
- `api`, `worker`, `portal`, `redis` and `searxng` (free web search) start together.
- `seed` creates one demo workspace and the logins above (skip with `LEADX_SEED_DEMO=0`). They are saved, so the next start prints the same ones.
- `tunnel` gives a free public HTTPS link that changes on every start (skip with `LEADX_TUNNEL=0`). Anyone with the link can reach the sign-in page, so share it only for testing.

Stop and restart
- `docker compose down` stops it and keeps everything.
- `docker compose down -v` also deletes the generated secrets and the saved demo login. The demo users stay in Supabase.

If it stops with a message
- "these settings are empty": a credential is missing from the command or `.env`.
- "no schema yet": run `SUPABASE_FULL_MIGRATION.sql` once in the Supabase SQL editor.
- "pending migration not applied" (a warning only): run `deploy/pending_migrations_2026-11-28.sql` there; autonomous campaigns fail until you do.

Notes
- Email sending is off until SES (or SMTP) is configured. Resend and Brevo forbid cold outreach in their policies, so use them only for system mail.
- Self-hosted Firecrawl is not in this command (it needs about 12 GB of memory). Chromium, Scrapling and Crawl4AI are inside the app image. To add Firecrawl see `docker-compose.firecrawl.yml`.
- For a permanent site on your own domain use `docker-compose.production.yml` (see `docs/PRODUCTION.md`).
- The author could not run Docker where this was built. The helper scripts, the database checks and the compose file were each run or validated separately; the first full `docker compose up` is yours.
