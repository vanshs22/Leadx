"""LOCAL TEST stand-in for the Supabase Auth (GoTrue) endpoints the portal and API call:
token, signup, user, logout, recover, verify (recovery link), admin/users and admin/generate_link.
Passwords live in auth.users.encrypted_password (bcrypt via pgcrypto). It acts like a project with "Confirm email" ON: signup gives no session and an unconfirmed user cannot sign in.
Admin calls need the service_role key. Reset mails go to the Resend stand-in, as with Resend set up as the SMTP server.
Test stack only: it signs tokens with the local test JWT secret."""
import json, os, secrets, time, urllib.parse, urllib.request, uuid
import psycopg2
import jwt  # PyJWT

SECRET = os.environ["JWT_SECRET"]
DSN = f"host=127.0.0.1 port={os.environ.get('PGPORT', '24329')} user=postgres dbname=leadx_e2e"


def _db():
    c = psycopg2.connect(DSN); c.autocommit = True
    return c


def _user_json(r):
    return {"id": str(r[0]), "aud": "authenticated", "role": "authenticated", "email": r[1], "email_confirmed_at": r[2].isoformat() if r[2] else None,
            "user_metadata": r[3] or {}, "app_metadata": {"provider": "email"}, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _session(r):
    now = int(time.time())
    claims = {"sub": str(r[0]), "email": r[1], "role": "authenticated", "aud": "authenticated", "iss": "local-auth-shim", "iat": now,
              "email_verified": bool(r[2]), "email_confirmed_at": r[2].isoformat() if r[2] else None, "user_metadata": r[3] or {}}
    access = jwt.encode({**claims, "exp": now + 3600}, SECRET, algorithm="HS256")
    refresh = jwt.encode({"sub": str(r[0]), "typ": "refresh", "aud": "authenticated", "exp": now + 7 * 86400, "jti": uuid.uuid4().hex}, SECRET, algorithm="HS256")
    return {"access_token": access, "token_type": "bearer", "expires_in": 3600, "expires_at": now + 3600, "refresh_token": refresh, "user": _user_json(r)}


def _by_email(cur, email):
    cur.execute("select id,email,email_confirmed_at,raw_user_meta_data from auth.users where lower(email)=lower(%s)", (email,)); return cur.fetchone()


COLS = "id,email,email_confirmed_at,raw_user_meta_data"
RECOVERY = {}  # token -> user id, single use


def _role(headers):
    try:
        return jwt.decode((headers.get("Authorization") or "").removeprefix("Bearer ").strip(), SECRET, algorithms=["HS256"], options={"verify_aud": False}).get("role")
    except Exception:
        return None


def _admin(cur, method, p, data):
    if p == "/admin/users" and method == "POST":
        if _by_email(cur, data["email"]):
            return 422, {"error_code": "email_exists", "msg": "A user with this email address has already been registered"}
        cur.execute(f"insert into auth.users(email, encrypted_password, email_confirmed_at) values (lower(%s), crypt(%s, gen_salt('bf')), case when %s then now() end) returning {COLS}",
                    (data["email"], data.get("password") or uuid.uuid4().hex, bool(data.get("email_confirm"))))
        return 200, _user_json(cur.fetchone())
    if p == "/admin/generate_link" and method == "POST" and data.get("type") == "recovery":
        r = _by_email(cur, data["email"])
        return (200, {**_user_json(r), "action_link": "", "email_otp": "", "hashed_token": "", "redirect_to": "", "verification_type": "recovery"}) if r else (404, {"error_code": "user_not_found", "msg": "User with this email not found"})
    uid = p.removeprefix("/admin/users/")
    if method == "PUT":
        if data.get("password"):
            cur.execute("update auth.users set encrypted_password=crypt(%s, gen_salt('bf')) where id=%s", (data["password"], uid))
        if data.get("email_confirm"):
            cur.execute("update auth.users set email_confirmed_at=coalesce(email_confirmed_at, now()) where id=%s", (uid,))
    cur.execute(f"select {COLS} from auth.users where id=%s", (uid,)); r = cur.fetchone()
    return (200, _user_json(r)) if r else (404, {"error_code": "user_not_found", "msg": "User not found"})


def _recover(cur, email, redirect):
    r = _by_email(cur, email)
    if r:  # the answer is the same for an unknown address
        token = secrets.token_hex(28); RECOVERY[token] = str(r[0])
        link = f"{os.environ['SUPABASE_PUBLIC_URL']}/auth/v1/verify?" + urllib.parse.urlencode({"token": token, "type": "recovery", "redirect_to": redirect})
        mail = {"from": "no-reply@leadx.test", "to": [r[1]], "subject": "Reset Your Password", "html": f'<a href="{link}">Reset Password</a>', "text": link}
        urllib.request.urlopen(urllib.request.Request(os.environ["RESEND_API_BASE"] + "/emails", json.dumps(mail).encode(), {"Authorization": "Bearer " + os.environ["RESEND_API_KEY"]}), timeout=5).read()
    return 200, {}


def handle(method, path, query, headers, body):
    """returns (status, json)"""
    p = path[len("/auth/v1"):]
    try:
        data = json.loads(body) if body else {}
    except Exception:
        return 400, {"msg": "invalid json"}
    with _db() as c, c.cursor() as cur:
        if p == "/health":
            return 200, {"name": "local-auth-shim"}
        if p.startswith("/admin/"):
            return _admin(cur, method, p, data) if _role(headers) == "service_role" else (403, {"error_code": "not_admin", "msg": "User not allowed"})
        if p == "/recover" and method == "POST":
            return _recover(cur, data.get("email", ""), (query.get("redirect_to") or [""])[0])
        if p == "/verify" and method == "GET":
            # Real Supabase sends the browser only to addresses on the redirect list (docs/DEPLOY.md section 4).
            target = (query.get("redirect_to") or [""])[0]; site = os.environ["PORTAL_URL"]
            target = target if target == site + "/reset-password" else site
            uid = RECOVERY.pop((query.get("token") or [""])[0], None)
            if not uid:
                return 303, {"location": target + "#error=access_denied&error_code=otp_expired&error_description=Email+link+is+invalid+or+has+expired"}
            cur.execute(f"update auth.users set email_confirmed_at=coalesce(email_confirmed_at, now()) where id=%s returning {COLS}", (uid,)); s = _session(cur.fetchone())
            return 303, {"location": target + "#" + urllib.parse.urlencode({**{k: s[k] for k in ("access_token", "expires_at", "expires_in", "refresh_token", "token_type")}, "type": "recovery"})}
        if p == "/token" and method == "POST":
            gt = (query.get("grant_type") or [""])[0]
            if gt == "password":
                cur.execute("select id,email,email_confirmed_at,raw_user_meta_data from auth.users where lower(email)=lower(%s) and encrypted_password = crypt(%s, encrypted_password)", (data.get("email", ""), data.get("password", "")))
                r = cur.fetchone()
                if r and not r[2]:
                    return 400, {"error_code": "email_not_confirmed", "msg": "Email not confirmed"}
                return (200, _session(r)) if r else (400, {"error": "invalid_grant", "error_description": "Invalid login credentials", "msg": "Invalid login credentials"})
            if gt == "refresh_token":
                try:
                    t = jwt.decode(data.get("refresh_token", ""), SECRET, algorithms=["HS256"], audience="authenticated")
                    assert t.get("typ") == "refresh"
                except Exception:
                    return 400, {"error": "invalid_grant", "msg": "Invalid Refresh Token"}
                cur.execute("select id,email,email_confirmed_at,raw_user_meta_data from auth.users where id=%s", (t["sub"],)); r = cur.fetchone()
                return (200, _session(r)) if r else (400, {"msg": "user not found"})
            return 400, {"msg": "unsupported grant_type"}
        if p == "/signup" and method == "POST":
            email, pw = str(data.get("email", "")).strip().lower(), str(data.get("password", ""))
            if "@" not in email or len(pw) < 8:
                return 422, {"msg": "Signup requires a valid email and a password of at least 8 characters", "error_code": "weak_password"}
            old = _by_email(cur, email)
            if old:  # a confirmed account is not revealed; an unconfirmed one keeps its first password
                return 200, {**_user_json(old), "id": str(uuid.uuid4()) if old[2] else str(old[0]), "email_confirmed_at": None}
            cur.execute("insert into auth.users(email, encrypted_password, email_confirmed_at, raw_user_meta_data) values (lower(%s), crypt(%s, gen_salt('bf')), null, %s::jsonb) returning id,email,email_confirmed_at,raw_user_meta_data",
                        (email, pw, json.dumps(data.get("data") or {})))
            return 200, _user_json(cur.fetchone())
        if p == "/user" and method in ("GET", "PUT"):
            tok = (headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            try:
                t = jwt.decode(tok, SECRET, algorithms=["HS256"], audience="authenticated")
            except Exception:
                return 401, {"msg": "invalid JWT"}
            if method == "PUT" and data.get("password"):
                cur.execute("select 1 from auth.users where id=%s and encrypted_password = crypt(%s, encrypted_password)", (t["sub"], data["password"]))
                if cur.fetchone():
                    return 422, {"error_code": "same_password", "msg": "New password should be different from the old password."}
                cur.execute("update auth.users set encrypted_password=crypt(%s, gen_salt('bf')) where id=%s", (data["password"], t["sub"]))
            cur.execute("select id,email,email_confirmed_at,raw_user_meta_data from auth.users where id=%s", (t["sub"],)); r = cur.fetchone()
            return (200, _user_json(r)) if r else (401, {"msg": "user not found"})
        if p == "/logout":
            return 204, None
    return 404, {"msg": "not implemented in the local auth shim"}


def set_password(email, password, tenant_meta=None):
    """test bootstrap helper: create or reset a user with a password"""
    with _db() as c, c.cursor() as cur:
        cur.execute("insert into auth.users(email, encrypted_password, email_confirmed_at, raw_user_meta_data) values (lower(%s), crypt(%s, gen_salt('bf')), now(), %s::jsonb) "
                    "on conflict (email) do update set encrypted_password = excluded.encrypted_password returning id", (email, password, json.dumps(tenant_meta or {})))
        return str(cur.fetchone()[0])
