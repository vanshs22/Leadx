"""A positive reply always becomes one deal; queued work survives crashes, limits and retries; replies never reach the wrong client."""
from __future__ import annotations

import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from app.integrations.prod import automation_engine as engine
from app.integrations.prod import email_outreach, imap_inbound, inbound_email, jobs, sequences

OLD = "2020-01-01T00:00:00+00:00"


def _event(**kw):
    return {"id": "ev1", "tenant_id": "t1", "event_type": "email.reply_received", "status": "queued", "attempts": 0,
            "available_at": OLD, "created_at": OLD,
            "payload": {"assignment_id": "a1", "category": "positive", "reply_score": 90}, **kw}


def _seed(fake, *, workflows=(), events=None):
    fake.store.update({
        "automation_events": events or [_event()],
        "workflow_definitions": [{"tenant_id": "t1", "enabled": True, "trigger_type": "email.reply_received", **w} for w in workflows],
        "lead_assignments": [{"id": "a1", "tenant_id": "t1", "lead_id": "l1", "crm_company_id": "c1", "crm_contact_id": "p1"}],
        "leads_global": [{"id": "l1", "name": "Acme Dental", "priority_score": 10}],
        "deal_stages": [
            {"id": "s1", "tenant_id": "t1", "slug": "new", "position": 1, "is_won": False, "is_lost": False},
            {"id": "s2", "tenant_id": "t1", "slug": "qualified", "position": 2, "is_won": False, "is_lost": False},
            {"id": "s3", "tenant_id": "t1", "slug": "proposal", "position": 3, "is_won": False, "is_lost": False},
        ],
        "deals": [], "tasks": [],
    })


@pytest.fixture
def run_jobs(monkeypatch):
    """Run each submitted job at once; a repeated idempotency key replays the finished job, as the real queue does."""
    seen: dict[str, dict] = {}
    monkeypatch.setattr(jobs, "submit", lambda kind, payload, **kw: seen.setdefault(kw["idempotency_key"], {"outcome": "accepted", "job_id": f"j{len(seen)}", "payload": payload}))
    done: set[str] = set()

    async def tick():
        await engine.dispatch_due_events()
        for key, job in list(seen.items()):
            if key not in done:
                done.add(key)
                await engine.process_events(limit=1, event_id=job["payload"]["source_event_id"])
    return tick


async def test_positive_reply_without_a_rule_makes_one_linked_deal_and_task(fake_supabase, run_jobs):
    _seed(fake_supabase)
    await run_jobs()
    await run_jobs()
    (deal,), (task,) = fake_supabase.rows("deals"), fake_supabase.rows("tasks")
    assert (deal["stage_id"], deal["company_id"], deal["primary_contact_id"]) == ("s2", "c1", "p1")
    assert (task["deal_id"], task["company_id"]) == (deal["id"], "c1")
    assert fake_supabase.rows("automation_events")[0]["status"] == "done"


async def test_worker_killed_midway_still_ends_with_one_deal(fake_supabase, run_jobs):
    _seed(fake_supabase)
    fake_supabase.rows("automation_events")[0].update(status="processing", attempts=1, locked_at=OLD)
    fake_supabase.rows("deals").append({"id": "d1", "tenant_id": "t1", "source_assignment_id": "a1", "status": "open", "stage_id": "s1"})
    await run_jobs()
    assert [d["stage_id"] for d in fake_supabase.rows("deals")] == ["s2"]
    assert len(fake_supabase.rows("tasks")) == 1


async def test_second_positive_reply_never_moves_a_deal_back(fake_supabase, run_jobs):
    _seed(fake_supabase)
    fake_supabase.rows("deals").append({"id": "d1", "tenant_id": "t1", "source_assignment_id": "a1", "status": "open", "stage_id": "s3"})
    await run_jobs()
    assert fake_supabase.rows("deals")[0]["stage_id"] == "s3"


async def test_broken_rule_does_not_block_the_deal_and_is_retried_with_a_new_job(fake_supabase, run_jobs):
    _seed(fake_supabase, workflows=[{"id": "w1", "graph": {"actions": [{"type": "nope"}]}}])
    await run_jobs()
    event = fake_supabase.rows("automation_events")[0]
    assert len(fake_supabase.rows("deals")) == 1 and event["status"] == "queued" and event["attempts"] == 1
    fake_supabase.rows("workflow_definitions")[0]["graph"] = {"actions": [{"type": "score_reply"}]}
    event["available_at"] = "2020-01-02T00:00:00+00:00"
    await run_jobs()
    assert event["status"] == "done" and len(fake_supabase.rows("deals")) == 1


async def test_retry_skips_actions_that_already_ran(fake_supabase, monkeypatch):
    calls: list[str] = []
    real = engine._action

    async def action(tenant, act, event):
        if act["type"] == "notify_owner":
            calls.append("notify")
            return {"ok": True}
        if act["type"] == "stop_sequence":
            calls.append("stop")
            return {"ok": len(calls) > 2, "error": "temporary"}
        return await real(tenant, act, event)
    monkeypatch.setattr(engine, "_action", action)
    _seed(fake_supabase, workflows=[{"id": "w1", "graph": {"actions": [{"type": "notify_owner"}, {"type": "stop_sequence"}]}}])
    await engine.process_events()
    fake_supabase.rows("automation_events")[0]["available_at"] = OLD
    await engine.process_events()
    assert calls == ["notify", "stop", "stop"]


async def test_job_handles_its_own_event(fake_supabase):
    _seed(fake_supabase, events=[_event(id="older"), _event(id="mine", created_at="2021-01-01T00:00:00+00:00")])
    await engine.process_events(limit=1, event_id="mine")
    assert {e["id"]: e["status"] for e in fake_supabase.rows("automation_events")} == {"older": "queued", "mine": "done"}


async def test_run_over_the_limit_waits_and_then_runs(fake_supabase):
    _seed(fake_supabase, workflows=[{"id": "w1", "max_concurrency": 1, "graph": {"actions": [{"type": "score_reply"}]}}])
    fake_supabase.store["workflow_runs"] = [{"id": "busy", "workflow_id": "w1", "status": "running"}]
    await engine.process_events()
    event = fake_supabase.rows("automation_events")[0]
    assert event["status"] == "queued" and event["attempts"] == 0
    fake_supabase.rows("workflow_runs")[0]["status"] = "completed"
    event["available_at"] = OLD
    await engine.process_events()
    assert event["status"] == "done" and [r["status"] for r in fake_supabase.rows("workflow_runs")] == ["completed", "completed"]


async def test_cooldown_delays_instead_of_dropping(fake_supabase):
    _seed(fake_supabase, workflows=[{"id": "w1", "cooldown_seconds": 600, "graph": {"actions": [{"type": "score_reply"}]}}])
    just_now = datetime.now(timezone.utc)
    fake_supabase.store["workflow_runs"] = [{"id": "prev", "workflow_id": "w1", "status": "completed", "completed_at": just_now.isoformat()}]
    await engine.process_events()
    event = fake_supabase.rows("automation_events")[0]
    assert event["status"] == "queued"
    assert datetime.fromisoformat(event["available_at"]) == just_now + timedelta(seconds=600)


async def test_rule_changes_only_its_own_clients_lead(fake_supabase):
    _seed(fake_supabase)
    fake_supabase.rows("lead_assignments").append({"id": "a2", "tenant_id": "t2", "lead_id": "l1"})
    res = await engine._action("t1", {"type": "update_lead", "params": {"lead_id": "l1", "priority_score": 99}}, _event())
    assert res["ok"]
    assert fake_supabase.rows("leads_global")[0]["priority_score"] == 10
    assert [a.get("custom_fields") for a in fake_supabase.rows("lead_assignments")] == [{"priority_score": 99}, None]


def _mail(sender="colleague@acme.com", body="Sounds good, call me", **headers):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = sender, "us@x.com", "Re: hi", headers.pop("mid", "<r1@acme.com>")
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m


@pytest.mark.parametrize("stored,header", [("<m1@us.com>", "<m1@us.com>"), ("0100abc-000000", "<0100abc-000000@email.amazonses.com>")])
async def test_reply_from_a_colleague_is_matched_by_thread(fake_supabase, stored, header):
    fake_supabase.store["email_sends"] = [{"tenant_id": "t1", "assignment_id": "a1", "provider_id": stored, "to_email": "owner@acme.com", "created_at": OLD}]
    ids = inbound_email.referenced_ids(_mail(In_Reply_To=header))
    assert await inbound_email._find_assignment("t1", "colleague@acme.com", ids) == "a1"
    assert await inbound_email._find_assignment("t2", "colleague@acme.com", ids) is None


async def test_reply_two_clients_could_own_is_held_not_guessed(fake_supabase, monkeypatch):
    fake_supabase.store["email_sends"] = [{"tenant_id": t, "to_email": "owner@acme.com", "provider_id": f"<{t}@us.com>"} for t in ("t1", "t2")]
    raw = _mail(sender="owner@acme.com").as_bytes()
    monkeypatch.setattr(imap_inbound, "_fetch_unseen", lambda *_a: [(b"1", raw)])
    monkeypatch.setattr(imap_inbound, "_mark_seen", lambda *_a: None)
    out = await imap_inbound.poll(client=object())
    (held,) = fake_supabase.rows("unmatched_replies")
    assert out["held"] == 1 and out["replies"] == 0 and held["candidate_tenants"] == ["t1", "t2"]
    assert not fake_supabase.rows("email_replies")
    threaded = _mail(sender="owner@acme.com", In_Reply_To="<t2@us.com>")
    assert await imap_inbound._tenants_for(threaded, "owner@acme.com") == ["t2"]


async def test_out_of_office_is_recorded_but_not_treated_as_an_answer(fake_supabase, monkeypatch):
    queued: list = []
    monkeypatch.setattr(engine, "enqueue_event", lambda *a: queued.append(a))
    out = await inbound_email.handle_reply(_mail(Auto_Submitted="auto-replied").as_string(), tenant_id="t1")
    assert out["ignored"] == "auto_reply" and not queued
    assert [r["category"] for r in fake_supabase.rows("email_replies")] == ["auto_reply"]


async def test_fake_bounce_notice_cannot_suppress_an_address(fake_supabase):
    """Anyone can mail the reply address: only a notice quoting a message we sent to that address may suppress it."""
    def notice(quoted):
        return (f"From: mailer-daemon@x.com\r\nTo: r@us.com\r\nSubject: Undeliverable\r\nMessage-ID: <{quoted}n@x.com>\r\n\r\n"
                f"Final-Recipient: rfc822; victim@acme.com\r\nStatus: 5.1.1 user unknown\r\nMessage-ID: <{quoted}@us.com>\r\n")
    fake_supabase.store["email_sends"] = [{"tenant_id": "t1", "to_email": "victim@acme.com", "provider_id": "<real@us.com>"}]
    await inbound_email.handle_reply(notice("fake"), tenant_id="t1")
    assert [b["suppressed"] for b in fake_supabase.rows("email_bounces")] == [False]
    await inbound_email.handle_reply(notice("real"), tenant_id="t1")
    assert [b["suppressed"] for b in fake_supabase.rows("email_bounces")] == [False, True]
    assert [(b["event_type"], b["bounce_type"]) for b in fake_supabase.rows("email_bounces")] == [("unproven_bounce", "Permanent"), ("Bounce", "Permanent")]  # only the real one counts towards the pause


async def test_reply_is_requeued_when_the_event_queue_was_down(fake_supabase, monkeypatch):
    queued: list[tuple] = []

    def enqueue(*args):
        queued.append(args)
        if len(queued) == 1:
            raise RuntimeError("queue down")
    monkeypatch.setattr(engine, "enqueue_event", enqueue)
    raw = _mail().as_string()
    assert (await inbound_email.handle_reply(raw, tenant_id="t1"))["ok"] is False
    assert (await inbound_email.handle_reply(raw, tenant_id="t1"))["ok"] is True
    assert len(fake_supabase.rows("email_replies")) == 1 and queued[0] == queued[1]


def test_not_sure_is_not_a_positive_reply():
    assert inbound_email.keyword_category("I'm not sure, what is this about?") != "positive"


@pytest.mark.parametrize("env", [{"RESEND_API_KEY": "k", "RESEND_FROM": "a@b.c"}, {"SMTP_HOST": "smtp.resend.com", "SMTP_USER": "a@b.c"}])
async def test_outreach_never_uses_providers_that_ban_cold_email(monkeypatch, env):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(email_outreach, "send_via_resend", lambda *a, **k: pytest.fail("cold email through Resend"))
    monkeypatch.setattr(email_outreach, "send_via_smtp_sync", lambda *a, **k: pytest.fail("cold email through a forbidden host"))
    assert (await email_outreach.send_with_cascade("x@y.com", "s", "h"))["ok"] is False


@pytest.mark.parametrize("stage,exc,uncertain", [
    ("connect", TimeoutError("connect"), False),
    ("sendmail", TimeoutError("no answer"), True),
    ("sendmail", smtplib.SMTPDataError(550, b"no"), False),
])
def test_smtp_reports_when_a_send_may_have_gone_out(monkeypatch, stage, exc, uncertain):
    class Server:
        def __init__(self, *a, **k):
            if stage == "connect":
                raise exc
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def ehlo(self): pass
        def starttls(self, context=None): pass
        def login(self, *a): pass
        def sendmail(self, *a): raise exc
    monkeypatch.setattr(smtplib, "SMTP", Server)
    monkeypatch.setenv("SMTP_HOST", "mail.example.com")
    monkeypatch.setenv("SMTP_FROM", "me@example.com")
    monkeypatch.setenv("SMTP_TLS", "1")
    res = email_outreach.send_via_smtp_sync("x@y.com", "s", "h")
    assert res["ok"] is False and res["uncertain"] is uncertain


async def test_editing_a_sequence_never_leaves_it_empty(fake_supabase, monkeypatch):
    fake_supabase.store.update({
        "email_sequences": [{"id": "q1", "tenant_id": "t1", "name": "Old", "status": "active"}],
        "email_sequence_steps": [{"id": f"s{i}", "sequence_id": "q1", "step_number": i, "subject": f"old {i}", "body_html": "x"} for i in (1, 2, 3)],
    })
    out = await sequences.update_sequence("t1", "q1", "New", [{"subject": "new 1", "body_html": "y"}])
    assert out["ok"] and [s["subject"] for s in fake_supabase.rows("email_sequence_steps")] == ["new 1"]


async def test_overture_reads_the_public_bucket_without_aws_credentials(monkeypatch):
    import httpx
    from app.integrations.prod import open_data
    monkeypatch.setattr(open_data, "_files_cache", {})
    monkeypatch.setattr(open_data.httpx, "get", lambda url, **k: httpx.Response(200, text="<Key>release/2026-01-01.0/a.parquet</Key>", request=httpx.Request("GET", url)))
    assert open_data._files("2026-01-01.0") == ["https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/release/2026-01-01.0/a.parquet"]


async def test_linkedin_cookie_scraping_is_off_by_default(monkeypatch):
    from app.integrations.prod import key_pool
    monkeypatch.delenv("LEADX_ALLOW_LOGGED_IN_SCRAPING", raising=False)
    monkeypatch.setenv("LINKEDIN_LI_AT_COOKIE", "x" * 60)
    with pytest.raises(key_pool.KeyPoolExhausted):
        await key_pool.get_linkedin_cookie()


async def test_a_wait_step_pauses_then_skips_when_the_lead_replied(fake_supabase):
    steps = [{"type": "score_reply"}, {"type": "wait", "params": {"days": 3}}, {"type": "create_task", "unless_replied": True, "params": {"title": "call"}}]
    for replied, tasks in ((False, 1), (True, 0)):
        _seed(fake_supabase, workflows=[{"id": "w1", "graph": {"actions": steps}}], events=[_event(payload={"assignment_id": "a1"}, created_at=OLD)])
        fake_supabase.store.update({"workflow_runs": [], "automation_executions": [], "tasks": [], "email_replies": []})
        await engine.process_events()
        event = fake_supabase.rows("automation_events")[0]
        assert event["status"] == "queued" and event["available_at"] > datetime.now(timezone.utc).isoformat()
        event["available_at"] = OLD
        await engine.process_events()  # woken early: still waiting
        assert event["status"] == "queued" and not fake_supabase.rows("tasks")
        if replied:
            fake_supabase.store["email_replies"] = [{"tenant_id": "t1", "assignment_id": "a1", "category": "interested", "created_at": "2020-06-01T00:00:00+00:00"}]
        run = fake_supabase.rows("workflow_runs")[0]
        run["current_node"] = run["current_node"].split("@")[0] + "@" + OLD
        event["available_at"] = OLD
        await engine.process_events()
        assert event["status"] == "done" and len(fake_supabase.rows("tasks")) == tasks
