"""One-shot step run after the API is healthy: creates a demo admin and a demo client workspace so there is a login to try.

Idempotent: credentials are saved in the data volume and reprinted on later starts. Set LEADX_SEED_DEMO=0 to skip.
Everything goes through the Supabase admin API and the app's own admin endpoints, the same path the admin UI uses."""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

import httpx

STATE = Path(os.getenv("LEADX_STATE_DIR", "/var/lib/leadx"))
API = os.getenv("LEADX_API_URL", "http://api:8000").rstrip("/")


def banner(lines: list[str]) -> None:
    width = max(len(x) for x in lines) + 4
    print("\n" + "=" * width + "\n" + "\n".join(f"  {x}" for x in lines) + "\n" + "=" * width + "\n", flush=True)


def main(env=os.environ) -> int:
    if (env.get("LEADX_SEED_DEMO", "1") or "1") == "0":
        print("demo seed skipped (LEADX_SEED_DEMO=0)")
        return 0
    saved = STATE / "demo_login.txt"
    if saved.exists():
        banner(["Demo logins (saved from the first start)"] + saved.read_text().splitlines())
        return 0
    base = env["SUPABASE_URL"].rstrip("/")
    key = (env.get("SUPABASE_SERVICE_ROLE_KEY") or env.get("SUPABASE_SERVICE_KEY") or "").strip()
    anon = env["SUPABASE_ANON_KEY"].strip()
    admin_h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    tag = secrets.token_hex(3)
    password = "Lx-" + secrets.token_urlsafe(12)
    admin_email, client_email = f"admin-{tag}@leadx-demo.test", f"client-{tag}@leadx-demo.test"

    with httpx.Client(timeout=60) as http:
        r = http.post(f"{base}/auth/v1/admin/users", headers=admin_h, json={"email": admin_email, "password": password, "email_confirm": True})
        if r.status_code >= 300:
            print(f"could not create the demo admin: HTTP {r.status_code} {r.text[:200]}", file=sys.stderr)
            return 1
        uid = r.json()["id"]
        r = http.post(f"{base}/rest/v1/platform_admins", headers=admin_h, json={"user_id": uid, "email": admin_email, "role": "super_admin", "active": True})
        if r.status_code >= 300:
            print(f"could not register the demo admin: HTTP {r.status_code} {r.text[:200]}", file=sys.stderr)
            return 1
        tok = http.post(f"{base}/auth/v1/token?grant_type=password", headers={"apikey": anon}, json={"email": admin_email, "password": password}).json().get("access_token")
        if not tok:
            print("demo admin login failed", file=sys.stderr)
            return 1
        auth = {"Authorization": f"Bearer {tok}"}
        r = http.post(f"{API}/leads/v2/tenants", headers=auth, json={"name": f"Acelune Demo {tag}", "plan": "growth", "leads_per_month_limit": 500})
        if r.status_code != 200:
            print(f"could not create the demo workspace: HTTP {r.status_code} {r.text[:200]}", file=sys.stderr)
            return 1
        tenant_id = (r.json().get("tenant") or r.json())["id"]
        r = http.post(f"{API}/leads/v2/admin/tenants/{tenant_id}/users", headers=auth,
                      json={"email": client_email, "password": password, "full_name": "Demo Client", "role": "owner"})
        if r.status_code != 200:
            print(f"could not create the demo client login: HTTP {r.status_code} {r.text[:200]}", file=sys.stderr)
            return 1

    lines = [f"Client  (open /login)       {client_email}", f"Admin   (open /admin/login) {admin_email}", f"Password (both)             {password}"]
    STATE.mkdir(parents=True, exist_ok=True)
    saved.write_text("\n".join(lines) + "\n")
    saved.chmod(0o600)
    banner(["Demo logins created"] + lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
