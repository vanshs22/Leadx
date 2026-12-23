"""tenant-health must not issue per-tenant queries for active tenants, and must keep the churn-risk rules."""
from datetime import datetime, timedelta, timezone

from app.api.prod import leads_api


class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self._lim = db, table, [], None

    def select(self, *a, **k): return self
    def order(self, *a, **k): return self
    def limit(self, n): self._lim = n; return self
    def range(self, a, b): self._lim = b - a + 1; return self
    def in_(self, col, vals): self.filters.append(lambda r: r.get(col) in vals); return self
    def eq(self, col, val): self.filters.append(lambda r: r.get(col) == val); return self
    def gte(self, col, val): self.filters.append(lambda r: str(r.get(col) or "") >= val); return self

    def execute(self):
        self.db.calls[self.table] = self.db.calls.get(self.table, 0) + 1
        rows = [r for r in self.db.rows.get(self.table, []) if all(f(r) for f in self.filters)]
        return type("R", (), {"data": rows[: self._lim] if self._lim else rows, "count": len(rows)})()


class _DB:
    def __init__(self, rows): self.rows, self.calls = rows, {}
    def table(self, name): return _Q(self, name)


def _run(monkeypatch, tenants, assignments, bad=()):
    db = _DB({"tenants": tenants, "lead_assignments": assignments, "bad_lead_reports": list(bad), "pipeline_runs": []})
    import app.memory.supabase_client as sc
    monkeypatch.setattr(sc, "get_supabase", lambda: db)
    monkeypatch.setattr(leads_api, "_read_query_with_retry", lambda f: f().execute())
    return leads_api.admin_tenant_health(), db


def test_risk_rules_and_call_count_do_not_scale_with_active_tenants(monkeypatch):
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=2)).isoformat()
    tenants = [{"id": f"t{i}", "name": f"T{i}", "plan": "growth", "created_at": recent, "status": "active"} for i in range(30)]
    assignments = [{"tenant_id": f"t{i}", "assigned_at": recent} for i in range(30)]
    out, db = _run(monkeypatch, tenants, assignments)
    assert out["summary"]["ok"] == 30
    assert sum(db.calls.values()) <= 5          # 1 tenants + 3 metrics (+ none per tenant); was 4 x 30 + 1


def test_never_active_and_churn_risk_are_still_detected(monkeypatch):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=40)).isoformat()
    tenants = [{"id": "never", "name": "N", "plan": "x", "created_at": old, "status": "active"},
               {"id": "churn", "name": "C", "plan": "x", "created_at": old, "status": "active"},
               {"id": "bad", "name": "B", "plan": "x", "created_at": old, "status": "active"}]
    assignments = [{"tenant_id": "churn", "assigned_at": old}, {"tenant_id": "bad", "assigned_at": (now - timedelta(days=1)).isoformat()}]
    bad = [{"tenant_id": "bad", "status": "open"}] * 3
    out, _ = _run(monkeypatch, tenants, assignments, bad)
    risk = {r["tenant_id"]: r["risk"] for r in out["tenants"]}
    assert risk == {"never": "never_active", "churn": "churn_risk", "bad": "quality_issues"}
