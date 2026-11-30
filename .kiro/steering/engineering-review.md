---
title: LeadX engineering review checklist
inclusion: always
---

# LeadX engineering review checklist

Adapted from ECC (`rules/python/fastapi.md`, `rules/common/security.md`, `agents/fastapi-reviewer.md`) and gstack's `/review` two-pass order. Applies to `sqlfix_latest/`.

## Before every commit
Run from `sqlfix_latest/`: `ruff check app services tests`, `pytest -q -m "not integration"`, `python scripts/check_migrations.py`, `python scripts/check_rls_coverage.py`. For `lead-crm-portal/`: `npx tsc --noEmit` and `npm run build`.

## Pass 1: critical (check first)
- Tenant isolation: every query on tenant data filters `tenant_id`, including `update` and `delete` by id. The backend uses the service-role key, so RLS does not protect it. Routes with a tenant id in the path must carry `require_tenant`, `require_admin`, `require_control_plane` or `require_platform_admin` (`tests/test_tenant_route_auth_coverage.py` enforces it).
- Injection: never put user text into a PostgREST `.or_()` or `.filter()` string; strip to a safe character set and cap length. Look for f-strings that build filters.
- Secrets: nothing hardcoded; persisted errors and traces go through `redact_secrets` / `redact_error`.
- Check-then-set races: use one conditional update or a DB function, not read then write. Settlement and quota changes are keyed and idempotent.
- Webhooks: verify the signature and fail closed when the secret is empty.

## Pass 2: informational
- Async routes: no blocking `requests` or sync I/O; use `aexec` / `offload`. External HTTP calls have timeouts.
- List endpoints are paginated and bounded (`Query(..., le=200)`). Write endpoints use Pydantic models with field constraints.
- Responses never include tokens, hashes or internal auth state. Unauthenticated routes return the minimum (`/health` in production returns `ok` only).
- CORS is an explicit allow-list in production; never `*` with credentials.
- Module-level `from x import get_supabase` freezes the client at import; call through the module so tests and failover can swap it.

## Tests
- Test real code. A test that asserts on a literal dict it just built proves nothing.
- Open specs live in `tests/known_open_specs.txt` (xfail, non-strict). Delete a line when its XPASS appears.
- Autouse fixtures in `tests/conftest.py` reset rate-limit globals; add a reset there when you add module-level state.

## Dependencies
`pip-audit -r requirements.lock --strict` gates CI. Raise the pin in `requirements.txt` and regenerate the lock; do not ignore an advisory without a written reason.
