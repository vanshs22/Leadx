"""Remove everything the QA harness created (tenants named QA-LIVE-*, their rows, QA auth users). Safe: only touches rows tied to those tenant ids / qa-*@example.test users."""
import json, os, sys
import httpx

SB, SK = os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"]
H = {"apikey": SK, "Authorization": "Bearer " + SK, "Content-Type": "application/json"}


def rest(method, path, **kw):
    return httpx.request(method, f"{SB}/rest/v1/{path}", headers={**H, "Prefer": "return=representation"}, timeout=60, **kw)


tenants = rest("GET", "tenants?select=id,name&name=like.QA-LIVE-*").json()
ids = [t["id"] for t in tenants]
print("qa tenants:", len(ids))
if ids:
    inlist = "(" + ",".join(ids) + ")"
    # discover every table with a tenant_id column via PostgREST OpenAPI
    spec = httpx.get(f"{SB}/rest/v1/", headers=H, timeout=60).json()
    tables = sorted(n for n, d in spec.get("definitions", {}).items() if "tenant_id" in d.get("properties", {}) and n != "tenants")
    for _ in range(4):  # FK order is unknown: retry passes until stable
        left = 0
        for t in tables:
            r = rest("DELETE", f"{t}?tenant_id=in.{inlist}")
            if r.status_code >= 300 and "23503" in r.text:
                left += 1
        if not left:
            break
    r = rest("DELETE", f"tenants?id=in.{inlist}")
    print("tenants delete:", r.status_code, r.text[:160] if r.status_code >= 300 else "ok")

# QA auth users + platform admin rows
users = httpx.get(f"{SB}/auth/v1/admin/users?per_page=200", headers=H, timeout=60).json().get("users", [])
qa = [u for u in users if (u.get("email") or "").startswith("qa-") and (u.get("email") or "").endswith("@example.test")]
for u in qa:
    rest("DELETE", f"platform_admins?user_id=eq.{u['id']}")
    rest("DELETE", f"tenant_members?user_id=eq.{u['id']}")
    d = httpx.delete(f"{SB}/auth/v1/admin/users/{u['id']}", headers=H, timeout=30)
print("qa auth users removed:", len(qa))
left = rest("GET", "tenants?select=id&name=like.QA-LIVE-*").json()
print("remaining qa tenants:", len(left))
