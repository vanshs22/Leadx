# LeadX 15.8 Production Runbook
See `docs/DEPLOY.md` for the steps of a deployment and `docs/CAPACITY.md` for measured sizes.


## Database
Apply the files in `supabase/migrations/` in timestamp order, or use `SUPABASE_FULL_MIGRATION.sql` for a clean install.

## Required production controls
- `ENVIRONMENT=production`
- `SUPABASE_URL` and server-only service-role key
- `LEAD_ENGINE_SERVICE_KEY`
- `INTEGRATION_OAUTH_STATE_SECRET` with at least 32 random bytes
- `REDIS_URL`
- `REQUIRE_DISTRIBUTED_RATE_LIMIT=1`

## Health
- `/health/ready` is the container readiness endpoint.
- Docker Compose uses `/health/ready` for its healthcheck.
- Each worker tests its page readers (direct, Scrapling, browser, Crawl4AI) when it starts. Results are on Admin > Scale, and a broken reader alerts admins. To run the test by hand: `python -m app.integrations.prod.reader_check`. Remove a reader you do not use from `LEADX_FETCH_PROVIDERS`.
- Sending pauses for a workspace at 2% hard bounces or 0.3% spam complaints once 50 or more emails have gone out, with a warning at 0.1% complaints (`AUTO_PAUSE_HARD_BOUNCE_PCT`, `AUTO_PAUSE_COMPLAINT_PCT`, `WARN_COMPLAINT_PCT`).

## Release gate
Run `python scripts/run_production_gate.py`. Live staging credentials are required for live cross-tenant/load gates; the gate never reports those as passed when they were not executed.
