Try LeadX at a public URL

This is the shortest path to a link you can open and share for testing. It was not run end to end by the author: the build sandbox has no Docker and cannot accept inbound connections, so check each step on your machine.

You need: Docker, your Supabase project (the schema is already applied), and about 10 minutes.

1. Copy `.env.example` to `.env` and fill in:
   - `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`
   - `NEXT_PUBLIC_SUPABASE_URL` and `NEXT_PUBLIC_SUPABASE_ANON_KEY` (the same two values; the portal reads them at build time)
   - `SERPER_API_KEY` (discovery)
   - `UNSUBSCRIBE_SECRET`, `LEAD_ENGINE_SERVICE_KEY`, `DELIVERY_CONFIG_KEY`, `INTEGRATION_OAUTH_STATE_SECRET`: any random 48+ character strings
   - Leave `LEAD_ENGINE_DEV_AUTH_BYPASS=0` so real sign-in is required.
2. Start everything (API, worker, Redis, SearXNG, portal):
   `docker compose up --build`
   Wait for `http://localhost:8000/health/ready` to return OK.
3. Open it locally at `http://localhost:3000`, or get a public HTTPS link with no domain or account:
   `cloudflared tunnel --url http://localhost:3000`
   It prints an `https://<random>.trycloudflare.com` address. The link works while that command runs.
4. In Supabase, go to Authentication, URL Configuration, and add that address to the Site URL and Redirect URLs. Without this, sign-in redirects fail.
5. Sign up, create a search (industry plus a city), and watch the run. Leads appear as they are assigned.

For a permanent site, use `docker-compose.production.yml` on a server with a domain (see `docs/PRODUCTION.md`). It needs immutable image digests and a Redis password, which the quick path above does not.

Sending email is off until you add SES (or SMTP). Resend and Brevo forbid cold outreach in their policies, so use them for system mail only.
