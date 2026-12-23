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
