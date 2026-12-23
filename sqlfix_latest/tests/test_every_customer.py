"""Background jobs must reach customer number 1,500 the same as customer number 1."""
from app.integrations.prod import alerts, billing_stripe, job_handlers


class Query:
    """Answers like Supabase: at most 1,000 rows, whatever was asked for."""

    def __init__(self, rows):
        self.rows, self.span = rows, (0, 999)

    def __getattr__(self, _):
        return lambda *a, **k: self

    def range(self, start, end):
        self.span = (start, min(end, start + 999))
        return self

    @property
    def data(self):
        return self.rows[self.span[0]:self.span[1] + 1]

    count = None


class Db:
    def __init__(self, **tables):
        self.tables = tables

    def table(self, name):
        q = Query(self.tables.get(name, []))
        q.execute = lambda: q
        return q


TENANTS = [{"id": f"tenant-{n:05d}", "name": f"Customer {n}"} for n in range(1500)]


async def test_the_no_deliveries_alert_checks_every_customer(monkeypatch):
    monkeypatch.setattr(alerts, "get_supabase", lambda: Db(tenants=TENANTS, icp_profiles=[{"id": "i"}]))
    message, = await alerts.check_tenant_zero_deliveries()
    assert message.startswith("1500 customers") and "and 1480 more" in message


async def test_billing_reports_every_customer(monkeypatch):
    billed = []

    async def report(tid, period):
        billed.append(tid)
        return {"ok": True}
    monkeypatch.setattr(billing_stripe, "_sb", lambda: Db(tenants=TENANTS))
    monkeypatch.setattr(billing_stripe, "report_usage_for_period", report)
    assert len(await billing_stripe.report_all_tenants()) == 1500
    assert len(set(billed)) == 1500


async def test_a_batch_job_goes_on_until_nothing_is_due():
    left = 1010

    async def step(limit):
        nonlocal left
        n = min(limit, left)
        left -= n
        return {"ok": True, "due": n}
    got = await job_handlers._drain(step, 25, "due")
    assert left == 0 and got["due"] == 1010 and got["ok"] is True


async def test_a_batch_job_stops_at_its_time_limit():
    async def endless(limit):
        return {"due": limit}
    assert (await job_handlers._drain(endless, 25, "due", seconds=0))["rounds"] == 1


async def test_every_due_automation_event_is_handed_off(monkeypatch, fake_supabase):
    from app.integrations.prod import automation_engine as engine, jobs
    fake_supabase.store.update(
        automation_events=[{"id": f"e{n:04d}", "tenant_id": f"t{n}", "event_type": "lead.assigned", "status": "queued",
                            "available_at": "2000-01-01T00:00:00+00:00", "created_at": "2000-01-01"} for n in range(1500)],
        workflow_definitions=[{"id": f"w{n}", "tenant_id": f"t{n}", "trigger_type": "lead.assigned", "enabled": True,
                               "version": 1, "graph": {}} for n in range(0, 1500, 2)])
    monkeypatch.setattr(engine, "_sb", lambda: fake_supabase)
    keys = []
    monkeypatch.setattr(jobs, "submit", lambda *a, **k: keys.append(k["idempotency_key"]) or {"outcome": "accepted", "job_id": "j"})
    result = await engine.dispatch_due_events(100)
    assert result["dispatched"] == len(set(keys)) == 750 and result["scanned"] == 1500


async def test_the_quality_check_refunds_only_dead_addresses(monkeypatch, fake_supabase):
    from datetime import datetime, timezone
    from app.integrations.prod import credits, email_outreach
    when = datetime.now(timezone.utc).isoformat()
    fake_supabase.store.update(
        lead_assignments=[{"id": f"a{n:04d}", "tenant_id": "t", "lead_id": f"l{n}", "delivered_at": when} for n in range(1200)],
        enrichment=[{"lead_id": f"l{n}", "email": f"x@{'dead' if n == 1100 else 'ok'}.com"} for n in range(1200)])
    monkeypatch.setattr(credits, "_sb", lambda: fake_supabase)
    credited = []

    async def deliverable(email):
        return "dead" not in email

    async def credit(tenant, assignment, kind, detail=None):
        credited.append((assignment, kind))
        return {"credited": 1}
    monkeypatch.setattr(email_outreach, "email_deliverable", deliverable)
    monkeypatch.setattr(credits, "credit_dead_contact", credit)
    result = await credits.run_quality_guarantee_tick()
    assert result["checked"] == 1200 and credited == [("a1100", "dead_email")]
