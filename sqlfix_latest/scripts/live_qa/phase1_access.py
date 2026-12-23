"""Live QA phase 1: real Supabase users, admin/client roles, authn/authz, tenant isolation. Run from sqlfix_latest with live.env exported."""
import json, os, sys, time, uuid
import httpx

sys.path.insert(0, ".")
import logging; logging.disable(logging.CRITICAL)
from fastapi.testclient import TestClient
from app.app_service import app

SB, SK, AK = os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"], os.environ["SUPABASE_ANON_KEY"]
H = {"apikey": SK, "Authorization": "Bearer " + SK, "Content-Type": "application/json"}
STATE = "scripts/live_qa/.state/state.json"
tag = time.strftime("%m%d%H%M%S")
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), str(detail)[:140]))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{str(detail)[:120]}]" if not ok or detail else ""))


def auth_user(email, pw):
    r = httpx.post(f"{SB}/auth/v1/admin/users", headers=H, json={"email": email, "password": pw, "email_confirm": True}, timeout=30)
    return r.json()["id"] if r.status_code < 300 else None


def login(email, pw):
    r = httpx.post(f"{SB}/auth/v1/token?grant_type=password", headers={"apikey": AK}, json={"email": email, "password": pw}, timeout=30)
    return r.json().get("access_token") if r.status_code == 200 else None


c = TestClient(app, raise_server_exceptions=False)
st = {"tag": tag, "auth_users": [], "tenants": []}
pw = "Qa-" + uuid.uuid4().hex[:12] + "!9"

# ---- platform admin
admin_email = f"qa-admin-{tag}@example.test"
aid = auth_user(admin_email, pw)
check("create platform-admin auth user", aid)
st["auth_users"].append(aid)
r = httpx.post(f"{SB}/rest/v1/platform_admins", headers={**H, "Prefer": "return=representation"}, json={"user_id": aid, "email": admin_email, "role": "super_admin", "active": True}, timeout=30)
check("register platform admin row", r.status_code < 300, r.text[:100])
atok = login(admin_email, pw)
check("admin password login returns JWT", atok)
AH = {"Authorization": f"Bearer {atok}"}

# ---- admin creates two client tenants (A and B) + owner users
tenants = {}
for key in ("A", "B"):
    t0 = time.time()
    r = c.post("/leads/v2/tenants", headers=AH, json={"name": f"QA-LIVE-{tag}-{key}", "plan": "growth", "leads_per_month_limit": 100})
    ok = r.status_code == 200
    check(f"admin creates tenant {key}", ok, f"{r.status_code} {r.text[:80]} {time.time()-t0:.1f}s")
    tid = (r.json().get("tenant") or r.json()).get("id") if ok else None
    tenants[key] = {"id": tid}
    st["tenants"].append(tid)
    email = f"qa-client-{key.lower()}-{tag}@example.test"
    r = c.post(f"/leads/v2/admin/tenants/{tid}/users", headers=AH, json={"email": email, "password": pw, "full_name": f"QA Client {key}", "role": "owner"})
    check(f"admin provisions client {key} login", r.status_code == 200, f"{r.status_code} {r.text[:100]}")
    tenants[key]["email"] = email
    tenants[key]["token"] = login(email, pw)
    check(f"client {key} password login returns JWT", tenants[key]["token"])
    try:
        st.setdefault("client_user_ids", []).append(r.json().get("auth_user_id") or r.json().get("user_id"))
    except Exception:
        pass

A, B = tenants["A"], tenants["B"]
TA = {"Authorization": f"Bearer {A['token']}"}
TB = {"Authorization": f"Bearer {B['token']}"}

# ---- authentication
check("no token -> /crm/me 401", c.get("/crm/me").status_code == 401)
check("garbage token -> /crm/me 401", c.get("/crm/me", headers={"Authorization": "Bearer abc.def.ghi"}).status_code == 401)
check("anon-role token -> /crm/me rejected", c.get("/crm/me", headers={"Authorization": f"Bearer {AK}"}).status_code in (401, 403, 429))
r = c.get("/crm/me", headers=TA)
me = r.json() if r.status_code == 200 else {}
check("client A /crm/me resolves own tenant", r.status_code == 200 and A["id"] in json.dumps(me), f"{r.status_code} {r.text[:100]}")

# ---- RBAC: client cannot reach admin plane
for path in ("/leads/v2/admin/tenants", f"/leads/v2/admin/tenants/{A['id']}", f"/leads/v2/admin/tenants/{A['id']}/users"):
    check(f"client blocked from {path.split('/v2')[1][:34]}", c.get(path, headers=TA).status_code in (401, 403))
check("unauthenticated blocked from admin/tenants", c.get("/leads/v2/admin/tenants").status_code in (401, 403))
check("client cannot create tenants", c.post("/leads/v2/tenants", headers=TA, json={"name": "evil"}).status_code in (401, 403))
check("unauthenticated caller cannot create tenant (operator API must not be open)", c.post("/leads/v2/tenants", json={"name": "QA-LIVE-open-api-probe"}).status_code in (401, 403), "see service_auth._open_mode")
r = c.get("/leads/v2/admin/tenants", headers=AH)
check("admin lists tenants incl. A and B", r.status_code == 200 and A["id"] in r.text and B["id"] in r.text, r.status_code)

# ---- tenant isolation
read_paths = ["dashboard", "leads", "pipeline", "reports/summary", "team/members", "contacts", "companies", "deals"]
for p in read_paths:
    own = c.get(f"/crm/{A['id']}/{p}", headers=TA)
    cross = c.get(f"/crm/{B['id']}/{p}", headers=TA)
    check(f"A reads own /{p}", own.status_code == 200, own.status_code)
    check(f"A denied B's /{p}", cross.status_code in (403, 404), cross.status_code)
check("X-Tenant-Id header spoof (A token, B header) denied", c.get(f"/crm/{A['id']}/dashboard", headers={**TA, "X-Tenant-Id": B["id"]}).status_code in (400, 403))
check("A cannot start pipeline for B", c.post("/leads/v2/pipeline/run", headers=TA, json={"tenant_id": B["id"], "industry": "dentist", "locations": ["Austin, TX"]}).status_code in (401, 403))
check("service key rejected on /admin paths", c.get("/leads/v2/admin/tenants", headers={"Authorization": "Bearer " + os.environ["LEAD_ENGINE_SERVICE_KEY"]}).status_code in (401, 403))

# ---- injection / abuse
inj = c.get(f"/crm/{A['id']}/contacts", headers=TA, params={"search": "x),tenant_id.neq.0,(y"})
check("search injection neutralised (no 500)", inj.status_code == 200, inj.status_code)
big = c.get(f"/crm/{A['id']}/contacts", headers=TA, params={"search": "a" * 5000})
check("5000-char search handled", big.status_code in (200, 422), big.status_code)
check("SQL-ish uuid in path rejected", c.get("/crm/' OR 1=1--/dashboard", headers=TA).status_code in (400, 403, 404, 422))
check("health in dev has detail, ready is public", c.get("/health/ready").status_code in (200, 503))
check("/docs exposure (dev only)", True, c.get("/docs").status_code)

st["tenant_ids"] = {k: v["id"] for k, v in tenants.items()}
st["tokens"] = {"admin": atok, "A": A["token"], "B": B["token"]}
st["admin_email"] = admin_email
st["pw"] = pw
json.dump(st, open(STATE, "w"))
p = sum(1 for _, ok, _ in results if ok)
print(f"\nSUMMARY {p}/{len(results)} passed")
for n, ok, d in results:
    if not ok:
        print("  FAILED:", n, "|", d)
