"""Live QA phase 4: client-driven autonomy. Campaign (auto_send OFF), automation play, agent mission. No emails are sent.
Run from sqlfix_latest with live.env exported. Each step prints PASS/FAIL with the evidence."""
import json, logging, os, sys, time
import httpx

sys.path.insert(0, ".")
logging.disable(logging.CRITICAL)
from fastapi.testclient import TestClient
from app.app_service import app as fastapi_app

SB, SK, AK = os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"], os.environ["SUPABASE_ANON_KEY"]
st = json.load(open("scripts/live_qa/.state/state.json"))
tid = st["tenant_ids"]["A"]
email = f"qa-client-a-{st['tag']}@example.test"
tok = httpx.post(f"{SB}/auth/v1/token?grant_type=password", headers={"apikey": AK}, json={"email": email, "password": st["pw"]}, timeout=30).json().get("access_token")
H = {"Authorization": f"Bearer {tok}"}
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{str(detail)[:230]}]" if detail else ""))


c = TestClient(fastapi_app, raise_server_exceptions=True)
with c:
    check("client login works", tok)
    # --- automations / plays
    r = c.get(f"/crm/{tid}/automations", headers=H)
    check("GET automations", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    r = c.post(f"/crm/{tid}/automations", headers=H, json={
        "name": "QA hot reply -> task", "trigger_type": "email.reply_received", "enabled": True,
        "graph": {"trigger": {"event": "email.reply_received", "conditions": []}, "actions": [{"type": "create_task", "params": {"title": "QA follow up", "priority": "high"}}]},
    })
    check("create automation", r.status_code in (200, 201), f"{r.status_code} {r.text[:200]}")
    auto_id = None
    try:
        j = r.json(); auto_id = (j.get("automation") or j).get("id")
    except Exception:
        pass
    r = c.get(f"/crm/{tid}/automations", headers=H)
    check("automation listed after create", auto_id and auto_id in r.text, r.text[:120])

    # --- sequence + campaign (auto_send False => drafts wait for approval, nothing is sent)
    r = c.post(f"/crm/{tid}/sequences", headers=H, json={"name": "QA seq", "steps": [{"subject": "Hi {{company}}", "body_html": "<p>Quick question about {{company}}.</p>", "body_text": "Quick question about {{company}}.", "delay_days": 0}]})
    check("create sequence", r.status_code in (200, 201), f"{r.status_code} {r.text[:160]}")
    seq_id = None
    try:
        j = r.json(); seq_id = (j.get("sequence") or j).get("id")
    except Exception:
        pass
    import traceback
    try:
      r = c.post(f"/crm/{tid}/campaigns", headers=H, json={
        "name": "QA autonomous growth", "sequence_id": seq_id, "locations": ["Memphis, TN"], "queries": ["landscaper"],
        "offer": "QA test offer", "daily_new_lead_limit": 5, "daily_email_limit": 5, "auto_send": False,
        "generate_ai_copy": False, "require_verified_email": False, "score_threshold": 0,
      })
    except Exception as e:
      print("CAMPAIGN_TRACE", type(e).__name__, str(e)[:200]); traceback.print_exc(limit=-5)
      class R: status_code=500; text=str(e)[:200]
      r = R()
    check("create campaign (auto_send off)", r.status_code in (200, 201), f"{r.status_code} {r.text[:240]}")
    camp = None
    try:
        j = r.json(); camp = (j.get("campaign") or j).get("id")
    except Exception:
        pass
    if camp:
        r = c.post(f"/crm/{tid}/campaigns/{camp}/activate", headers=H)
        check("activate campaign", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
        r = c.get(f"/crm/{tid}/campaigns/{camp}/status", headers=H)
        check("campaign status endpoint", r.status_code == 200, f"{r.status_code} {r.text[:260]}")
        r = c.post(f"/crm/{tid}/campaigns/{camp}/run-now", headers=H)
        check("campaign run-now accepted", r.status_code in (200, 202), f"{r.status_code} {r.text[:300]}")
        r = c.get(f"/crm/{tid}/campaigns/{camp}/drafts", headers=H)
        check("drafts endpoint", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
        r = c.post(f"/crm/{tid}/campaigns/{camp}/pause", headers=H)
        check("pause campaign", r.status_code == 200, f"{r.status_code} {r.text[:120]}")

    # --- agent mission
    r = c.post(f"/crm/{tid}/agent-missions", headers=H, json={"objective": "QA: find 3 landscapers in Memphis", "requested_target": 3, "mode": "assist", "input_data": {"industry": "landscaper", "locations": ["Memphis, TN"]}})
    check("create agent mission", r.status_code in (200, 201), f"{r.status_code} {r.text[:260]}")
    mid = None
    try:
        mid = r.json()["mission"]["id"]
    except Exception:
        pass
    if mid:
        r = c.get(f"/crm/{tid}/agent-missions/{mid}", headers=H)
        check("mission readable with task graph", r.status_code == 200 and "tasks" in r.text, f"{r.status_code} tasks={r.text.count('task_type')}")
        r = c.post(f"/crm/{tid}/agent-missions/{mid}/cancel", headers=H)
        check("mission cancel", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    # agents list
    r = c.get(f"/crm/{tid}/agents", headers=H)
    check("agents catalogue", r.status_code == 200, f"{r.status_code} count={r.text.count('agent_id')}")
    # cross-tenant: B's token must not drive A's campaign
    tokB = st["tokens"]["B"]
    r = c.get(f"/crm/{tid}/campaigns", headers={"Authorization": f"Bearer {tokB}"})
    check("tenant B cannot list A's campaigns", r.status_code in (401, 403, 404), r.status_code)

print(f"\nSUMMARY {sum(res)}/{len(res)} passed")
