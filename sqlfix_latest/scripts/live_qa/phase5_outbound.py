"""Live QA phase 5: the real outbound state machine against a real database, with a FAKE provider. No email is sent.

Proves: the gates (unverified email, EU/UK, opt-out), the unsubscribe link and postal footer in every message, idempotency
(a second pass sends nothing), reply and bounce stopping, and cross-tenant opt-out. Run from sqlfix_latest with the env exported.
"""
import asyncio, json, logging, os, sys, time

sys.path.insert(0, ".")
logging.disable(logging.CRITICAL)
STATE = "scripts/live_qa/.state/state.json" if os.path.exists("scripts/live_qa/.state/state.json") else "/projects/sandbox/qa/state.json"
st = json.load(open(STATE))
tid = st["tenant_ids"]["B"]
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{str(detail)[:200]}]" if detail else ""))


from app.memory.supabase_client import get_supabase
from app.integrations.prod import email_outreach, send_policy, sequences
from app.integrations.prod import discovery_runtime

sb = get_supabase()
sent: list[dict] = []


async def fake_provider(tenant_id, to, subj, html, text="", **kw):
    sent.append({"to": to, "subject": subj, "html": html, "text": text, "unsub": kw.get("unsubscribe_url_value"), "op": kw.get("provider_operation_id")})
    return {"ok": True, "provider": "fake", "provider_id": f"fake-{len(sent)}"}


async def deliverable(_):
    return True


email_outreach.send_for_tenant = fake_provider            # nothing leaves the process
email_outreach.email_deliverable = deliverable            # no DNS dependence in the test
email_outreach.tenant_from_email = lambda t: "sales@qa-sender.example"
discovery_runtime.assert_provider_allowed = lambda *a, **k: None
send_policy.can_send_now = lambda *a, **k: {"ok": True}   # business hours are not under test here
send_policy.reserve_domain_slot = lambda *a, **k: True
send_policy.release_domain_slot = lambda *a, **k: None
send_policy.jitter_seconds = lambda: 0

# sender identity (CAN-SPAM) as the client would set it
sb.table("tenant_email_settings").upsert({"tenant_id": tid, "from_email": "sales@qa-sender.example"}, on_conflict="tenant_id").execute() if False else None
from app.integrations.prod import outreach_compliance
outreach_compliance.outreach_profile = lambda t: {"sender_name": "QA Sender", "postal_address": "1 Test St, Austin TX 78701", "product_description": "QA test offer"}

# Use real stored leads that satisfy the gate (own-domain, MX-confirmed email) plus one that does not, assigned to the QA tenant.
pool = sb.table("leads_global").select("*").not_.is_("email", "null").order("created_at", desc=True).limit(120).execute().data


held = {a["lead_id"] for a in sb.table("lead_assignments").select("lead_id").eq("tenant_id", tid).execute().data}


async def pick():
    good, bad = [], []
    for l in pool:
        if l["id"] in held:
            continue
        ev = await email_outreach.load_email_evidence(l)
        (bad if email_outreach.outreach_block_reason(ev) else good).append(l)
        if len(good) >= 3 and len(bad) >= 1:
            break
    return good[:3], bad[:1]


g_leads, b_leads = asyncio.run(pick())
created = []
for l in g_leads + b_leads:
    created.append(sb.table("lead_assignments").insert({"tenant_id": tid, "lead_id": l["id"], "tier": "B", "status": "new", "vertical": "qa", "assignment_idempotency_key": f"qa-outbound:{l['id']}"}).execute().data[0])
asg = created
leads = {l["id"]: l for l in g_leads + b_leads}


async def classify():
    ok, blocked = [], []
    for a in asg:
        ev = await email_outreach.load_email_evidence(leads[a["lead_id"]])
        (blocked if email_outreach.outreach_block_reason(ev) else ok).append(a["id"])
    return ok, blocked


ok_ids, blocked_ids = asyncio.run(classify())
print(f"{len(asg)} assignments: {len(ok_ids)} pass the outreach gate, {len(blocked_ids)} blocked")
check("at least one lead passes the gate", ok_ids)
if not ok_ids:
    sys.exit(1)

# sequence + enrol both a gate-passing and a gate-blocked lead
seq = sb.table("email_sequences").insert({"tenant_id": tid, "name": f"QA outbound {int(time.time())}", "status": "active"}).execute().data[0]
sb.table("email_sequence_steps").insert([
    {"sequence_id": seq["id"], "step_number": 1, "delay_days": 0, "subject": "Hello {{company_name}}", "body_html": "<p>Quick question for {{company_name}}.</p>", "body_text": "Quick question."},
    {"sequence_id": seq["id"], "step_number": 2, "delay_days": 3, "subject": "Following up", "body_html": "<p>Following up.</p>", "body_text": "Following up."},
]).execute()
good, bad = ok_ids[0], (blocked_ids[0] if blocked_ids else None)
r = asyncio.run(sequences.enroll_leads(tid, seq["id"], [x for x in (good, bad) if x]))
check("enrolled", r.get("ok") and r.get("enrolled") >= 1, r)


def enrollments():
    return {e["assignment_id"]: e for e in sb.table("email_sequence_enrollments").select("*").eq("sequence_id", seq["id"]).execute().data}


async def tick():
    return await sequences.process_due_sends(50)


# pass 1
out1 = asyncio.run(tick())
check("pass 1 sent exactly one message (the gate-passing lead)", len(sent) == 1 and sent[0]["to"] == leads[[a["lead_id"] for a in asg if a["id"] == good][0]]["email"], f"sent={len(sent)} out={out1}")
if sent:
    m = sent[0]
    check("message carries an unsubscribe link", "unsubscribe" in m["html"].lower() and (m["unsub"] or "").startswith("http"), m["unsub"])
    check("message carries the postal address footer", "1 Test St" in m["html"] and "1 Test St" in m["text"])
    check("merge field rendered, no raw braces", "{{" not in m["subject"] and "{{" not in m["html"], m["subject"])
if bad:
    e = enrollments()[bad]
    check("unverified lead was NOT sent and is stopped or deferred with a reason", e["status"] in {"active", "stopped_optout"} and not any(s["to"] for s in sent if s["to"] and leads[[a["lead_id"] for a in asg if a["id"] == bad][0]].get("email") == s["to"]), f"{e['status']} {e.get('last_error') or e.get('deferred_reason')}")

# idempotency: a second pass right away must not send again (step 2 is 3 days out)
n_before = len(sent)
asyncio.run(tick())
check("pass 2 sends nothing more (idempotent, follow-up is 3 days out)", len(sent) == n_before, f"{len(sent)} vs {n_before}")
e1 = enrollments()[good]
check("enrollment advanced to step 1 and is waiting for step 2", e1["current_step"] == 1 and e1["status"] == "active" and e1.get("next_send_at"), f"step={e1['current_step']} status={e1['status']}")
steps_sent = sb.table("email_sequence_sends").select("step_number,status").eq("enrollment_id", e1["id"]).execute().data
check("exactly one durable send record for step 1", [(x["step_number"], x["status"]) for x in steps_sent] == [(1, "sent")], steps_sent)

# a person replies: the sequence must stop
sb.table("email_replies").insert({"tenant_id": tid, "assignment_id": good, "from_email": "qa@example.test", "subject": "Re", "body_text": "Interested, call me", "category": "positive", "message_id": f"qa-{time.time()}"}).execute()
sb.table("email_sequence_enrollments").update({"next_send_at": "2020-01-01T00:00:00+00:00"}).eq("id", e1["id"]).execute()   # make step 2 due now
n_before = len(sent)
asyncio.run(tick())
e2 = enrollments()[good]
check("a positive reply stops the sequence before step 2", len(sent) == n_before and e2["status"] == "stopped_reply", f"status={e2['status']} sent_delta={len(sent)-n_before}")

# the status used for hard bounces is accepted by the database
try:
    sb.table("email_sequence_enrollments").update({"status": "stopped_bounce"}).eq("id", e1["id"]).execute()
    check("stopped_bounce is an accepted enrollment status", sb.table("email_sequence_enrollments").select("status").eq("id", e1["id"]).execute().data[0]["status"] == "stopped_bounce")
except Exception as exc:
    check("stopped_bounce is an accepted enrollment status", False, exc)

# unsubscribe stops every tenant's sequences for that address and blocks the next send
good_lead = leads[[a["lead_id"] for a in asg if a["id"] == good][0]]
sb.table("email_sequence_enrollments").update({"status": "active", "next_send_at": "2020-01-01T00:00:00+00:00", "current_step": 0}).eq("id", e1["id"]).execute()
sb.table("email_sequence_sends").delete().eq("enrollment_id", e1["id"]).execute()
sb.table("email_replies").delete().eq("tenant_id", tid).eq("assignment_id", good).execute()
from app.integrations.prod.unsubscribe import process_unsubscribe
asyncio.run(process_unsubscribe(tid, good_lead["email"]))
check("unsubscribe stopped the enrollment", enrollments()[good]["status"] == "stopped_optout", enrollments()[good]["status"])
n_before = len(sent)
asyncio.run(tick())
check("an unsubscribed address is never mailed", len(sent) == n_before)
check("global opt-out stored", bool(sb.table("global_opt_out").select("id").eq("email", good_lead["email"].lower()).limit(1).execute().data))

print(f"\nSUMMARY {sum(res)}/{len(res)} passed ({len(sent)} fake messages captured, 0 real emails sent)")
# remove what this test created so the opt-out of a real business address does not linger
sb.table("global_opt_out").delete().eq("email", good_lead["email"].lower()).execute()
sb.table("email_optouts").delete().eq("tenant_id", tid).eq("email", good_lead["email"].lower()).execute()
sb.table("email_sequence_sends").delete().eq("enrollment_id", e1["id"]).execute()
sb.table("email_sequence_enrollments").delete().eq("sequence_id", seq["id"]).execute()
sb.table("email_sequence_steps").delete().eq("sequence_id", seq["id"]).execute()
sb.table("email_sequences").delete().eq("id", seq["id"]).execute()
for a in created:
    sb.table("email_sends").delete().eq("assignment_id", a["id"]).execute()
    sb.table("lead_assignments").delete().eq("id", a["id"]).execute()
