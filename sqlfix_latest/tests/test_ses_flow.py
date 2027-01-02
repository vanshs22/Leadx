"""One pass through a customer's own domain: first mail, follow-up in the same conversation, reply, STOP, unsubscribe,
bounce and complaint, all arriving through the real webhook routes. Only AWS, DNS and the clock are stood in for."""
import asyncio
import json
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.crm import crm_api, crm_extras_api
from app.integrations.prod import (
    audit_log, discovery_runtime, email_outreach, inbound_email, send_policy, sequences, ses_domain, ses_events, suppression, unsubscribe,
)

_LOADED = (audit_log, crm_api, inbound_email, ses_events, suppression, unsubscribe)  # imported so fake_supabase can patch them
LEADS = ["ann", "bob", "cat", "dan", "eve"]


class Ses:
    def __init__(self):
        self.sent = []

    def send_email(self, **kw):
        self.sent.append(kw)
        return {"MessageId": f"m-{len(self.sent)}"}


@pytest.fixture
def world(fake_supabase, monkeypatch):
    ses = Ses()
    for name, value in {"SES_CONFIGURATION_SET": "leadx", "REPLY_DOMAIN": "reply.ours.test", "SES_SNS_TOPIC_ARN": "arn:aws:sns:us-east-1:1:leadx",
                        "UNSUBSCRIBE_SECRET": "u" * 40, "WEBHOOK_SECRET": "hook", "AWS_REGION": "us-east-1", "SENDER_NAME": "Client",
                        "SENDER_POSTAL_ADDRESS": "1 Main St, Hoboken NJ", "PRODUCT_DESCRIPTION": "Websites"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(ses_domain, "_client", lambda service="sesv2": ses)
    monkeypatch.setattr(ses_domain, "ses_configured", lambda: True)
    monkeypatch.setattr(discovery_runtime, "assert_provider_allowed", lambda *_: None)
    monkeypatch.setattr(send_policy, "can_send_now", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(send_policy, "reserve_domain_slot", lambda *a: True)
    monkeypatch.setattr(send_policy, "record_touch", lambda *a, **k: None)
    monkeypatch.setattr(send_policy, "jitter_seconds", lambda: 0)
    async def deliverable(_): return True
    monkeypatch.setattr(email_outreach, "email_deliverable", deliverable)
    async def nothing(*a, **k): return None
    monkeypatch.setattr(unsubscribe, "notify_tenant", nothing)
    monkeypatch.setattr(inbound_email, "_enqueue_reply", lambda *a: True)

    due = "2000-01-01T00:00:00+00:00"
    fake_supabase.store.update({
        "tenant_email_settings": [{"tenant_id": "t1", "domain": "client.com", "from_email": "sales@client.com", "from_name": "Client",
                                   "domain_verified": True}],
        "email_sequences": [{"id": "seq1", "tenant_id": "t1", "status": "active"}],
        "email_sequence_steps": [
            {"id": "s1", "sequence_id": "seq1", "step_number": 1, "delay_days": 0, "subject": "Your website", "body_html": "Hi"},
            {"id": "s2", "sequence_id": "seq1", "step_number": 2, "delay_days": 3, "subject": "Following up", "body_html": "Still keen?"},
            {"id": "s3", "sequence_id": "seq1", "step_number": 3, "delay_days": 7, "subject": "Last one", "body_html": "Closing the loop."}],
        "email_sequence_enrollments": [
            {"id": f"e-{n}", "tenant_id": "t1", "sequence_id": "seq1", "assignment_id": f"a-{n}", "current_step": 0, "status": "active",
             "next_send_at": due} for n in LEADS],
        "lead_assignments": [{"id": f"a-{n}", "tenant_id": "t1", "lead_id": f"l-{n}", "status": "new"} for n in LEADS],
        "leads_global": [{"id": f"l-{n}", "name": n.title(), "email": f"{n}@lead.com", "state": "TX", "email_valid": True} for n in LEADS],
    })
    app = FastAPI()
    app.include_router(crm_api.crm_public_router)
    app.include_router(crm_extras_api.public_router, prefix="" if crm_extras_api.public_router.prefix else "/crm")
    return type("W", (), {"ses": ses, "db": fake_supabase, "web": TestClient(app)})


def send_due(world):
    for e in world.db.store["email_sequence_enrollments"]:
        if e["status"] == "active":
            e["next_send_at"] = "2000-01-01T00:00:00+00:00"
    before = len(world.ses.sent)
    asyncio.run(sequences.process_due_sends(limit=20))
    return {m["Destination"]["ToAddresses"][0].split("@")[0]: (f"m-{before + i + 1}", m) for i, m in enumerate(world.ses.sent[before:])}


def headers(message):
    return {h["Name"]: h["Value"] for h in message["Content"]["Simple"]["Headers"]}


def notify(world, route, message, event_id):
    r = world.web.post(f"/crm/webhooks/{route}?secret=hook", json={"Type": "Notification", "MessageId": event_id, "Message": json.dumps(message)})
    assert r.status_code == 200, r.text
    return r.json()


def reply(world, sender, sent_id, body):
    mime = (f"From: {sender}\nTo: replies+t1@reply.ours.test\nSubject: Re: Your website\nMessage-ID: <{sender}-{sent_id}>\n"
            f"In-Reply-To: <{sent_id}@email.amazonses.com>\n\n{body}\n")
    return notify(world, "ses-inbound", {"notificationType": "Received", "content": mime}, f"in-{sender}-{sent_id}")


def status(world, name):
    return next(e["status"] for e in world.db.store["email_sequence_enrollments"] if e["id"] == f"e-{name}")


def test_send_follow_up_reply_opt_out_bounce_and_complaint(world):
    first = send_due(world)
    assert sorted(first) == LEADS
    ann_id, ann = first["ann"]
    assert ann["FromEmailAddress"] == "Client <sales@client.com>" and ann["TenantName"] == "leadx-t1"
    assert ann["ReplyToAddresses"] == ["replies+t1@reply.ours.test"]

    # Bob says STOP, Cat clicks unsubscribe, Dan's address bounces, Eve marks it as spam.
    assert reply(world, "bob@lead.com", first["bob"][0], "STOP")["category"] == "opt_out"
    token = parse_qs(urlparse(headers(first["cat"][1])["List-Unsubscribe"].strip("<>")).query)["token"][0]
    assert world.web.post(f"/crm/unsubscribe?token={token}").status_code == 200
    notify(world, "ses-events", {"eventType": "Bounce", "bounce": {"bounceType": "Permanent", "bounceSubType": "General",
                                 "bouncedRecipients": [{"emailAddress": "dan@lead.com"}]}}, "b1")
    notify(world, "ses-events", {"eventType": "Complaint", "complaint": {"complainedRecipients": [{"emailAddress": "eve@lead.com"}]}}, "c1")
    assert {r["event_type"] for r in world.db.store["email_bounces"] if r["tenant_id"] == "t1"} == {"Bounce", "Complaint"}

    # Only Ann gets the follow-up, in the same conversation.
    second = send_due(world)
    assert list(second) == ["ann"]
    follow_id, follow = second["ann"]
    assert follow["Content"]["Simple"]["Subject"]["Data"] == "Re: Your website"
    assert headers(follow)["In-Reply-To"] == f"<{ann_id}@email.amazonses.com>"

    # Ann answers: the sequence stops, and nobody who left is written to again.
    assert reply(world, "ann@lead.com", follow_id, "Sounds good, call me")["category"] == "positive"
    assert send_due(world) == {}
    assert {n: status(world, n) for n in LEADS} == {
        "ann": "stopped_reply", "bob": "stopped_optout", "cat": "stopped_optout", "dan": "stopped_optout", "eve": "stopped_optout"}
    for name in ["bob", "cat", "dan", "eve"]:
        assert asyncio.run(email_outreach.is_email_opted_out("t1", f"{name}@lead.com")), name
