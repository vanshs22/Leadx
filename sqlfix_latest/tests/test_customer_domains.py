"""A customer sends from their own domain through our SES account: only the domain's owner may, and replies, opt-outs,
bounces and complaints all come back."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.crm import crm_api
from app.integrations.prod import email_outreach, inbound_email, sender_auth, ses_domain
from app.middleware.auth import TenantContext, require_tenant
from tests.conftest import FakeSupabase

CNAME = {"type": "CNAME", "name": "t1._domainkey.client.com", "value": "t1.dkim.amazonses.com"}


class Ses:
    """The part of SESv2 and STS the app calls, remembering every call."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(**kw):
            self.calls.append((name, kw))
            if name == "get_email_identity":  # already verified in the account, whoever registered it
                return {"VerifiedForSendingStatus": True, "DkimAttributes": {"Status": "SUCCESS", "Tokens": ["t1"]}}
            if name == "get_caller_identity":
                return {"Account": "123456789012"}
            return {"MessageId": "m-1"}
        return call

    def named(self, name):
        return [kw for n, kw in self.calls if n == name]


@pytest.fixture
def world(monkeypatch):
    ses, dns, db = Ses(), {}, FakeSupabase({})
    monkeypatch.setenv("UNSUBSCRIBE_SECRET", "u" * 40)
    monkeypatch.setenv("SES_CONFIGURATION_SET", "leadx")
    monkeypatch.setenv("REPLY_DOMAIN", "reply.ours.test")
    monkeypatch.setenv("SES_SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:leadx")
    monkeypatch.setattr(ses_domain, "_client", lambda service="sesv2": ses)
    monkeypatch.setattr(ses_domain, "ses_status", lambda: {"ok": True, "ready": True})
    monkeypatch.setattr(ses_domain, "ses_configured", lambda: True)
    monkeypatch.setattr(sender_auth, "_txt", lambda name: dns.get(name, []))
    monkeypatch.setattr(sender_auth, "_cname", lambda name: dns.get(name, []))
    monkeypatch.setattr(crm_api, "_sb", lambda: db)
    monkeypatch.setattr(email_outreach, "_sb", lambda: db)
    monkeypatch.setattr(inbound_email, "get_supabase", lambda: db)
    return type("W", (), {"ses": ses, "dns": dns, "db": db})


def client(tenant="t1", role="owner", email="boss@client.com"):
    app = FastAPI()
    app.include_router(crm_api.router)
    app.dependency_overrides[require_tenant] = lambda: TenantContext(tenant_id=tenant, user_id="u1", role=role, email=email)
    return TestClient(app)


def connect(c, tenant="t1", **extra):
    return c.post(f"/crm/{tenant}/email-settings/domain", json={"domain": "client.com", "from_email": "sales@client.com", "from_name": "Client", **extra})


def row(world):
    return world.db.store["tenant_email_settings"][0]


def verify(world, c, tenant="t1"):
    txt = next(r for r in connect(c, tenant).json()["dns_records"] if r["type"] == "TXT")
    world.dns[txt["name"]] = [txt["value"]]
    return c.post(f"/crm/{tenant}/email-settings/check").json()


def test_a_domain_already_verified_in_the_account_cannot_be_claimed_without_its_dns(world):
    c = client()
    first = connect(c).json()
    assert first["verified"] is False and row(world)["domain_verified"] is False
    txt = first["dns_records"][-1]
    assert (txt["type"], txt["name"]) == ("TXT", "_acelune.client.com")

    world.dns[txt["name"]] = ["acelune-verify=the-code-of-someone-else"]
    assert c.post("/crm/t1/email-settings/check").json()["verified"] is False

    world.dns[txt["name"]] = [txt["value"]]
    assert c.post("/crm/t1/email-settings/check").json()["verified"] is True
    assert row(world)["domain_verified"] is True


def test_a_proof_that_is_taken_down_ends_the_sending_but_a_dns_hiccup_does_not(world):
    c = client()
    assert verify(world, c)["verified"] is True
    world.dns["_acelune.client.com"] = None  # the lookup itself failed
    assert c.post("/crm/t1/email-settings/check").json()["verified"] is True
    world.dns["_acelune.client.com"] = []  # the record is gone, although SES still calls the domain verified
    assert c.post("/crm/t1/email-settings/check").json()["verified"] is False


def test_a_new_owner_of_a_domain_ends_the_old_workspace_unless_both_are_published(world):
    assert verify(world, client())["verified"] is True
    old_code = world.dns["_acelune.client.com"]
    new = client(tenant="t2")
    code = next(r for r in connect(new, "t2").json()["dns_records"] if r["type"] == "TXT")["value"]
    world.dns["_acelune.client.com"] = old_code + [code]  # one company, two workspaces
    new.post("/crm/t2/email-settings/check")
    assert [r["domain_verified"] for r in world.db.store["tenant_email_settings"]] == [True, True]
    world.dns["_acelune.client.com"] = [code]  # the domain has changed hands
    new.post("/crm/t2/email-settings/check")
    assert {r["tenant_id"]: r["domain_verified"] for r in world.db.store["tenant_email_settings"]} == {"t1": False, "t2": True}


def test_every_workspace_gets_its_own_code_and_its_own_ses_tenant(world):
    c = client()
    assert verify(world, c)["verified"] is True
    assert world.ses.named("create_tenant") == [{"TenantName": "leadx-t1"}]
    assert {a["ResourceArn"].split(":", 5)[5] for a in world.ses.named("create_tenant_resource_association")} == {
        "identity/client.com", "configuration-set/leadx"}
    assert ses_domain.ownership_record("t1", "client.com") != ses_domain.ownership_record("t2", "client.com")


def test_the_sending_domain_of_a_named_sender_is_the_domain_alone():
    from app.integrations.prod.send_policy import sending_domain
    assert sending_domain("Acelune <no-reply@Leadx.test>") == "leadx.test" and sending_domain("a@b.test") == "b.test"


def test_only_owners_and_admins_change_the_sending_domain(world):
    c = client(role="member")
    assert connect(c).status_code == 403
    assert c.post("/crm/t1/email-settings/check").status_code == 403
    assert c.delete("/crm/t1/email-settings/domain").status_code == 403
    assert c.post("/crm/t1/email-settings/test").status_code == 403


def test_the_domain_page_stays_closed_until_replies_and_bounces_can_come_back(world, monkeypatch):
    monkeypatch.delenv("REPLY_DOMAIN")
    c = client()
    assert connect(c).status_code == 503
    assert c.get("/crm/t1/email-settings").json()["ses_account_ready"] is False
    world.db.store["tenant_email_settings"] = [{"tenant_id": "t1", "domain": "client.com", "from_email": "sales@client.com", "domain_verified": True}]
    assert asyncio.run(email_outreach.send_for_tenant("t1", "x@lead.com", "Hi", "<p>Hi</p>"))["error"] == "ses_setup_incomplete"
    assert asyncio.run(email_outreach.mail_ready("t1")) is False


def test_a_domain_send_names_the_tenant_and_configuration_set_without_an_account_lookup(world):
    c = client()
    verify(world, c)
    world.ses.calls.clear()
    assert asyncio.run(email_outreach.send_for_tenant("t1", "x@lead.com", "Hi", "<p>Hi</p>"))["ok"]
    sent = world.ses.named("send_email")[0]
    assert sent["TenantName"] == "leadx-t1" and sent["ConfigurationSetName"] == "leadx"
    assert sent["FromEmailAddress"] == "Client <sales@client.com>"
    assert not world.ses.named("get_account")


def test_a_sender_name_cannot_smuggle_in_another_address(world):
    c = client()
    connect(c, from_name="Boss <ceo@victim.com>,")
    assert "<" not in row(world)["from_name"] and "," not in row(world)["from_name"]
    assert connect(c, from_email="a@victim.com>, x@client.com").status_code == 400


def test_reply_copies_go_only_to_the_domain_or_to_the_person_setting_it_up(world):
    c = client(email="boss@gmail.test")
    assert connect(c, reply_to="stranger@elsewhere.test").status_code == 400
    assert connect(c, reply_to="boss@gmail.test").status_code == 200
    assert connect(c, reply_to="inbox@client.com").status_code == 200


def test_send_me_a_test_goes_only_to_the_signed_in_person(world):
    c = client()
    assert c.post("/crm/t1/email-settings/test").status_code == 400  # nothing verified yet
    verify(world, c)
    assert c.post("/crm/t1/email-settings/test", json={"to": "someone@else.test"}).json() == {"ok": True, "to": "boss@client.com"}
    assert world.ses.named("send_email")[-1]["Destination"] == {"ToAddresses": ["boss@client.com"]}


def test_removing_the_domain_keeps_the_booking_link(world):
    c = client()
    world.db.store["tenant_email_settings"] = [{"tenant_id": "t1", "booking_url": "https://cal.test/x", "domain": "client.com",
                                                "from_email": "sales@client.com", "domain_verified": True}]
    assert c.delete("/crm/t1/email-settings/domain").status_code == 200
    assert row(world)["booking_url"] == "https://cal.test/x"
    assert not row(world).get("domain") and not row(world).get("from_email") and row(world)["domain_verified"] is False


@pytest.mark.parametrize("body", [
    "STOP", "Stop.", "stop please\n\nSent from my iPhone", "Please do not email me again", "don't contact us"])
def test_a_plain_stop_is_an_opt_out(body):
    assert inbound_email.keyword_category(body) == "opt_out"


@pytest.mark.parametrize("body", ["We stop at five, call me tomorrow", "Can you stop by on Friday?", "Non-stop week, sounds good"])
def test_the_word_stop_in_a_sentence_is_not(body):
    assert inbound_email.keyword_category(body) != "opt_out"


def _mail(sender, body, extra=""):
    return (f"From: {sender}\nTo: replies+t1@reply.ours.test\nSubject: Re: Hi\nMessage-ID: <{sender}>\n{extra}\n{body}\n")


@pytest.fixture
def quiet(monkeypatch):
    """Keep reply handling to the database: no automation queue, notifications or learning."""
    from app.integrations.prod import unsubscribe
    async def nothing(*a, **k): return None
    monkeypatch.setattr(inbound_email, "_enqueue_reply", lambda *a: True)
    monkeypatch.setattr(unsubscribe, "notify_tenant", nothing)
    monkeypatch.setattr(unsubscribe, "get_supabase", lambda: inbound_email.get_supabase())


def test_an_opt_out_from_a_colleague_also_blocks_the_address_we_wrote_to(world, quiet, monkeypatch):
    from app.integrations.prod import suppression
    blocked = []
    async def add(**kw): blocked.append(kw["email"])
    monkeypatch.setattr(suppression, "add_global_opt_out", add)
    world.db.store["email_sends"] = [{"tenant_id": "t1", "assignment_id": "a1", "to_email": "owner@lead.com", "provider_id": "abc"}]
    asyncio.run(inbound_email.handle_reply(_mail("assistant@lead.com", "STOP", "In-Reply-To: <abc@email.amazonses.com>\n")))
    assert sorted(blocked) == ["assistant@lead.com", "owner@lead.com"]


def test_a_reply_too_big_for_sns_is_read_from_our_bucket_only(world, quiet, monkeypatch):
    class Body:
        def read(self, n): return _mail("owner@lead.com", "Sounds good, call me").encode()
    class S3:
        def get_object(self, **kw):
            assert kw == {"Bucket": "ours", "Key": "in/1"}
            return {"Body": Body()}
    monkeypatch.setattr(ses_domain, "_client", lambda service="sesv2": S3())
    monkeypatch.setenv("SES_INBOUND_BUCKET", "ours")

    def received(bucket):
        message = {"notificationType": "Received", "receipt": {"action": {"type": "S3", "bucketName": bucket, "objectKey": "in/1"}}}
        return asyncio.run(inbound_email.handle_sns_payload({"Type": "Notification", "Message": message}))

    assert received("someone-elses")["ok"] is False
    assert received("ours")["ok"] is True
    assert world.db.store["email_replies"][0]["from_email"] == "owner@lead.com"


def test_a_bounce_notice_on_the_shared_topic_is_left_to_the_events_webhook():
    body = {"Type": "Notification", "Message": {"eventType": "Bounce"}}
    assert asyncio.run(inbound_email.handle_sns_payload(body)) == {"ok": True, "ignored": "Bounce"}


def test_the_customer_gets_a_copy_of_each_reply(world, quiet, monkeypatch):
    class Copies(list):
        headers = None
    copies = Copies()
    async def resend(to, subject, html, text="", **kw):
        copies.append((to, kw.get("reply_to"), text))
        copies.headers = kw.get("extra_headers")
        return {"ok": True}
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setattr(email_outreach, "send_via_resend", resend)
    settings = {"tenant_id": "t1", "domain": "client.com", "reply_to": "boss@client.com", "domain_verified": True}
    world.db.store["tenant_email_settings"] = [settings]
    world.db.store["email_sends"] = [{"tenant_id": "t1", "assignment_id": "a1", "to_email": "owner@lead.com", "provider_id": "abc"}]
    # Anyone can write to the public reply address: mail that answers nothing we sent is filed, never forwarded.
    asyncio.run(inbound_email.handle_reply(_mail("stranger@bad.test", "Click this")))
    assert not copies
    answers = "In-Reply-To: <abc@email.amazonses.com>\n"
    asyncio.run(inbound_email.handle_reply(_mail("owner@lead.com", "Tell me more", answers)))
    (to, answer_to, text), = copies
    assert (to, answer_to) == ("boss@client.com", "owner@lead.com") and "Tell me more" in text
    assert copies.headers == {"Auto-Submitted": "auto-generated"}
    settings["domain_verified"] = False  # an unproven domain names nobody we may mail
    asyncio.run(inbound_email.handle_reply(_mail("owner@lead.com", "Again", answers + "X-N: 2\n").replace("<owner@lead.com>", "<2@lead.com>")))
    assert len(copies) == 1


def test_a_stop_is_not_lost_when_blocking_fails_the_first_time(world, quiet, monkeypatch):
    from app.integrations.prod import unsubscribe
    blocked, down = [], [True]
    async def unsubscribe_now(tenant_id, email, *a):
        if down.pop() if down else False:
            raise RuntimeError("database unreachable")
        blocked.append(email)
    monkeypatch.setattr(unsubscribe, "process_unsubscribe", unsubscribe_now)
    with pytest.raises(RuntimeError):
        asyncio.run(inbound_email.handle_reply(_mail("owner@lead.com", "STOP")))
    asyncio.run(inbound_email.handle_reply(_mail("owner@lead.com", "STOP")))  # SNS delivers it again
    assert blocked == ["owner@lead.com"]


@pytest.mark.parametrize("outcome", ["raise", "not_ok"])
def test_a_failed_inbound_delivery_can_be_sent_again(world, monkeypatch, outcome):
    from app.integrations.prod import audit_log, net_safety
    async def signed(body): return True, ""
    monkeypatch.setattr(net_safety, "verify_sns_envelope", signed)
    monkeypatch.setattr(audit_log, "_sb", lambda: world.db)
    async def broken(body):
        if outcome == "raise":
            raise RuntimeError("bucket unreachable")
        return {"ok": False, "error": "not queued"}
    monkeypatch.setattr(inbound_email, "handle_sns_payload", broken)
    app = FastAPI()
    app.include_router(crm_api.crm_public_router)
    response = TestClient(app, raise_server_exceptions=False).post("/crm/webhooks/ses-inbound", json={"MessageId": "n1"})
    assert response.status_code == (500 if outcome == "raise" else 503)
    assert not world.db.store.get("webhook_events")
