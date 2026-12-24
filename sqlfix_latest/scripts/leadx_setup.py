"""One-shot preflight run by `docker compose up` before the API and worker start.

1. Refuses to start with a clear message when required credentials are missing or wrong.
2. Generates the internal secrets once and keeps them in the data volume, so nobody has to invent them.
3. Checks that the database has the schema (and says exactly which SQL file to run when it does not).

Secrets are written to <state>/secrets.env (mode 600) and sourced by the api and worker; values are never printed."""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

import httpx

STATE = Path(os.getenv("LEADX_STATE_DIR", "/var/lib/leadx"))
GENERATED = ("LEAD_ENGINE_SERVICE_KEY", "DELIVERY_CONFIG_KEY", "UNSUBSCRIBE_SECRET", "INTEGRATION_OAUTH_STATE_SECRET", "WEBHOOK_SECRET")
CORE_TABLES = ("tenants", "leads_global", "lead_assignments", "jobs", "pipeline_runs", "platform_admins")
# Added by deploy/pending_migrations_2026-11-28.sql; the app runs without them but fetch history and campaigns need them.
LATER_CHECKS = (("fetch_outcomes", "id"), ("fetch_attempts", "id"), ("autonomous_campaigns", "auto_send"))


def service_key(env) -> str:
    return (env.get("SUPABASE_SERVICE_ROLE_KEY") or env.get("SUPABASE_SERVICE_KEY") or "").strip()


def missing_env(env) -> list[str]:
    need = {"SUPABASE_URL": env.get("SUPABASE_URL"), "SUPABASE_ANON_KEY": env.get("SUPABASE_ANON_KEY"), "SUPABASE_SERVICE_ROLE_KEY": service_key(env)}
    return [name for name, value in need.items() if not (value or "").strip()]


def ensure_secrets(path: Path, env) -> list[str]:
    """Create the secrets file once. Keys already set in the environment are left alone; existing generated keys are kept."""
    have: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, _, value = line.partition("=")
                have[key.strip()] = value.strip()
    added = [k for k in GENERATED if k not in have and not (env.get(k) or "").strip()]
    for key in added:
        have[key] = secrets.token_urlsafe(48)  # urlsafe alphabet only, so the file is safe to `source`
    path.parent.mkdir(parents=True, exist_ok=True)
    if added or not path.exists():  # always leave a file behind: the api and worker `source` it and a missing file aborts their shell
        path.write_text("".join(f"{k}={v}\n" for k, v in have.items()))
    path.chmod(0o600)
    return added


def probe(base: str, key: str, table: str, column: str = "*") -> int:
    r = httpx.get(f"{base.rstrip('/')}/rest/v1/{table}", params={"select": column, "limit": 1},
                  headers={"apikey": key, "Authorization": f"Bearer {key}"}, timeout=20)
    return r.status_code


def main(env=os.environ) -> int:
    missing = missing_env(env)
    if missing:
        print("\nAcelune cannot start: these settings are empty:\n  " + "\n  ".join(missing), file=sys.stderr)
        print("\nRun it again with them set, for example:\n  SUPABASE_URL=https://xxxx.supabase.co SUPABASE_ANON_KEY=... "
              "SUPABASE_SERVICE_ROLE_KEY=... SERPER_API_KEY=... docker compose up --build\n(or put the same lines in a file named .env next to docker-compose.yml)\n", file=sys.stderr)
        return 1
    base, key = env["SUPABASE_URL"].strip(), service_key(env)
    try:
        status = probe(base, key, CORE_TABLES[0])
    except httpx.HTTPError as exc:
        print(f"\nAcelune cannot reach Supabase at {base}: {type(exc).__name__}. Check SUPABASE_URL.\n", file=sys.stderr)
        return 1
    if status in (401, 403):
        print("\nSupabase rejected the service key. SUPABASE_SERVICE_ROLE_KEY must be the 'service_role' key (Project Settings, API), copied in full.\n", file=sys.stderr)
        return 1
    absent = [t for t in CORE_TABLES if probe(base, key, t) in (404, 400)]
    if absent:
        print(f"\nThe database has no schema yet (missing: {', '.join(absent)}).\nIn the Supabase SQL editor run SUPABASE_FULL_MIGRATION.sql from the repository, then start again.\n", file=sys.stderr)
        return 1
    later = [f"{t}.{c}" if c != "id" else t for t, c in LATER_CHECKS if probe(base, key, t, c) in (404, 400)]
    if later:
        print(f"WARNING: pending migration not applied ({', '.join(later)}). Run deploy/pending_migrations_2026-11-28.sql in the Supabase SQL editor; autonomous campaigns fail until then.")
    added = ensure_secrets(STATE / "secrets.env", env)
    print("secrets: generated " + ", ".join(added) if added else "secrets: already present")
    if not (env.get("SERPER_API_KEY") or "").strip():
        print("NOTE: SERPER_API_KEY is empty, so discovery uses the free sources only (OpenStreetMap, Overture, directories).")
    print("setup ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
