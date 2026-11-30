# Live QA harness

Runs the product against a real Supabase project with real users, real providers and a real browser. **It writes data**: it
creates `QA-LIVE-*` tenants and `qa-*@example.test` users, runs pipelines, and `cleanup.py` removes what it can (tenants that
own immutable `economic_ledger_events` rows cannot be deleted; they are inert).

Use a staging project, never production. Export the environment first (`SUPABASE_URL`, `SUPABASE_ANON_KEY`,
`SUPABASE_SERVICE_KEY`, `SUPABASE_JWT_SECRET`, `SERPER_API_KEY`, ...) and run from `sqlfix_latest/`.

| Step | Command | Proves |
|---|---|---|
| 1 | `python scripts/live_qa/phase1_access.py` | admin and client login, RBAC, tenant isolation, injection and abuse inputs |
| 2 | `python scripts/live_qa/phase3_worker.py 10 hvac "Nashville, TN" 200` | enqueue -> worker -> completed run, with timing and lead quality |
| 3 | `python scripts/live_qa/phase4_autonomy.py` | automations, sequences, agent missions, campaigns |
| 4 | `node scripts/live_qa/ui_test.mjs` (needs the built portal and API running) | every client page in Chromium |
| 5 | `node scripts/live_qa/admin_ui.mjs` | every operator page |
| 6 | `node scripts/live_qa/rt_badge.mjs` | realtime badge stays Live across reloads |
| 7 | `python scripts/live_qa/cleanup.py` | removes QA data |

`reset_jobs.py` cancels active QA jobs between runs (only one pipeline may be active per tenant).
Notes learned the hard way: access tokens last about an hour; `?sync=1` pipeline runs are dev-only and leave the job queued, so
test the production path with `phase3_worker.py`; the portal must be built with `NEXT_PUBLIC_SUPABASE_URL`/`ANON_KEY` set.

## phase5_outbound.py
Exercises the outbound state machine with a fake provider (no real mail). Needs `UNSUBSCRIBE_SECRET` (>=32 chars) and `PUBLIC_API_URL` in the environment. In production, an empty `UNSUBSCRIBE_SECRET` makes every send fail closed.
