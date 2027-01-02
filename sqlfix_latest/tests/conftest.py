"""
Shared test fixtures.

Key goal: tests exercise the REAL modules in backend/, never local copies.
To make that possible without a live database, `fake_supabase` provides an
in-memory stand-in for the supabase-py client covering the query surface the
app actually uses (table/select/eq/order/limit/range/insert/update/upsert/
delete/execute/rpc).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Some legacy suites import shared fakes as `from conftest import ...`.
# Pytest may load this file as `tests.conftest`, so expose the same module
# under the compatibility name as well.
sys.modules.setdefault("conftest", sys.modules[__name__])

import pytest

os.environ.setdefault("LEADX_SUBAREA_SWEEP", "0")  # unit tests must not call Nominatim/Overpass
os.environ.setdefault("LEADX_ZIP_SWEEP", "0")  # or zippopotam.us

# tests/rig is a script-style harness: importing it patches os.environ, enricher.enrich_one and the Supabase client for the
# whole process. Run it on its own: `pytest tests/rig --rootdir=. -p no:cacheprovider --override-ini=addopts=` (its own invocation).
collect_ignore_glob = [] if any("rig" in a for a in sys.argv) else ["rig/*"]

# Import the app package consistently regardless of where pytest is invoked.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Deterministic env so importing app modules never reaches for real services.
# Discovery tests must not reach Overture/NPPES/directories on the live internet; opt in per test.
os.environ.setdefault("LEADX_FREE_SOURCES", "osm")
os.environ.setdefault("LEADX_DISCOVERY_DNS_CHECK", "0")  # fake test domains must not be dropped; tests/test_fetch_recovery.py turns it on
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")


class _Result:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count

    def execute(self):  # rpc(...).execute(), as in the real client
        return self


class _Query:
    """Chainable query that filters an in-memory list of dict rows."""

    def __init__(self, store: dict, table: str):
        self._store = store
        self._table = table
        self._rows = list(store.get(table, []))
        self._want_count = False
        self._pending_update = None

    # -- filters -----------------------------------------------------------
    def select(self, *_a, count=None, **_kw):
        self._want_count = count is not None
        return self

    def eq(self, col, val):
        self._rows = [r for r in self._rows if r.get(col) == val]
        return self

    def or_(self, filters):
        """Only the two forms the app uses: col.eq.value and col.is.null."""
        parts = [f.split(".", 2) for f in filters.split(",")]
        assert all(op == "eq" or (op, val) == ("is", "null") for _, op, val in parts), filters
        self._rows = [r for r in self._rows
                      if any(r.get(col) == val if op == "eq" else r.get(col) is None for col, op, val in parts)]
        return self

    def neq(self, col, val):
        self._rows = [r for r in self._rows if r.get(col) != val]
        return self

    def in_(self, col, vals):
        vs = set(vals or [])
        self._rows = [r for r in self._rows if r.get(col) in vs]
        return self

    def lte(self, col, val):
        self._rows = [r for r in self._rows if (r.get(col) or "") <= val]
        return self

    def lt(self, col, val):
        self._rows = [r for r in self._rows if (r.get(col) or "") < val]
        return self

    def gt(self, col, val):
        self._rows = [r for r in self._rows if r.get(col) is not None and r.get(col) > val]
        return self

    def gte(self, col, val):
        self._rows = [r for r in self._rows if (r.get(col) or "") >= val]
        return self

    def ilike(self, col, pattern):
        needle = (pattern or "").strip("%*").lower()
        self._rows = [r for r in self._rows if needle in str(r.get(col) or "").lower()]
        return self

    def contains(self, col, vals):
        self._rows = [
            r for r in self._rows
            if set(vals or []).issubset(set(r.get(col) or []))
        ]
        return self

    def is_(self, col, _val):
        self._rows = [r for r in self._rows if r.get(col) is None]
        return self

    @property
    def not_(self):
        query = self

        class Not:
            def contains(self, col, vals):
                query._rows = [r for r in query._rows if not set(vals or []).issubset(set(r.get(col) or []))]
                return query

        return Not()

    # -- shaping -----------------------------------------------------------
    def order(self, col, desc=False, nullsfirst=False, **_kw):
        self._rows.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=bool(desc))
        return self

    def limit(self, n):
        self._rows = self._rows[:n]
        return self

    def range(self, start, end):
        self._rows = self._rows[start:end + 1]
        return self

    def single(self):
        return self

    # -- writes ------------------------------------------------------------
    def insert(self, payload):
        rows = payload if isinstance(payload, list) else [payload]
        added = []
        for row in rows:
            row = dict(row)
            row.setdefault("id", f"{self._table}-{len(self._store.setdefault(self._table, [])) + 1}")
            self._store.setdefault(self._table, []).append(row)
            added.append(row)
        self._rows = added
        return self

    def upsert(self, payload, on_conflict=None):
        rows = payload if isinstance(payload, list) else [payload]
        keys = [k.strip() for k in (on_conflict or "id").split(",")]
        out = []
        bucket = self._store.setdefault(self._table, [])
        for row in rows:
            row = dict(row)
            match = next(
                (r for r in bucket if all(r.get(k) == row.get(k) for k in keys)),
                None,
            )
            if match:
                match.update(row)
                out.append(match)
            else:
                row.setdefault("id", f"{self._table}-{len(bucket) + 1}")
                bucket.append(row)
                out.append(row)
        self._rows = out
        return self

    def update(self, payload):
        self._pending_update = dict(payload)
        return self

    def delete(self):
        self._pending_delete = True  # applied in execute(), after the filters that follow it
        return self

    def execute(self):
        if getattr(self, "_pending_delete", False):
            doomed = {id(r) for r in self._rows}
            self._store[self._table] = [r for r in self._store.get(self._table, []) if id(r) not in doomed]
        if self._pending_update is not None:
            for row in self._rows:
                row.update(self._pending_update)
            self._pending_update = None
        return _Result(self._rows, count=len(self._rows) if self._want_count else None)


class FakeSupabase:
    """Minimal in-memory supabase-py stand-in."""

    def __init__(self, seed: dict | None = None):
        self.store: dict[str, list[dict]] = {k: list(v) for k, v in (seed or {}).items()}
        self.rpc_calls: list[tuple[str, dict]] = []
        self.rpc_returns: dict[str, object] = {}

    def table(self, name: str) -> _Query:
        return _Query(self.store, name)

    def rpc(self, fn: str, params: dict | None = None):
        self.rpc_calls.append((fn, params or {}))
        return _Result(self.rpc_returns.get(fn, []))

    # convenience for assertions
    def rows(self, table: str) -> list[dict]:
        return self.store.get(table, [])


@pytest.fixture
def fake_supabase(monkeypatch):
    """
    Patch get_supabase() everywhere it is imported so real app code runs
    against the in-memory store.
    """
    fake = FakeSupabase()

    import app.memory.supabase_client as sc
    monkeypatch.setattr(sc, "get_supabase", lambda: fake)

    # Modules that did `from ... import get_supabase` hold their own reference.
    for mod in list(sys.modules.values()):
        if mod and getattr(mod, "__name__", "").startswith("app."):
            if hasattr(mod, "get_supabase"):
                monkeypatch.setattr(mod, "get_supabase", lambda: fake, raising=False)
    return fake


@pytest.fixture
def sample_lead() -> dict:
    """A realistic enriched lead dict as the pipeline would build it."""
    return {
        "name": "Glow Med Spa",
        "company_name": "Glow Med Spa",
        "phone": "(201) 555-0100",
        "phone_normalized": "2015550100",
        "phone_e164": "+12015550100",
        "website": "https://glowmedspa.com",
        "website_domain": "glowmedspa.com",
        "address": "12 Washington St, Hoboken, NJ",
        "city": "Hoboken",
        "business_status": "OPERATIONAL",
        "google_rating": 4.8,
        "review_count": 120,
        "email": "hello@glowmedspa.com",
        "email_valid": True,
        "has_booking": True,
        "booking_platform": "Mindbody",
        "services": ["botox", "filler", "hydrafacial"],
        "social_links": {"instagram": "glowmedspa"},
        "owner_name": "Dana Cruz",
        "enrichment_ok": True,
        "sources_hit": ["maps", "web"],
        "category": "Medical spa",
    }



def without_observed_at(value):
    """Drop per-call `observed_at` wall-clock stamps so two discovery calls can be compared."""
    if isinstance(value, dict):
        return {k: without_observed_at(v) for k, v in value.items() if k != "observed_at"}
    if isinstance(value, (list, tuple)):
        return [without_observed_at(v) for v in value]
    return value


@pytest.fixture(autouse=True)
def _isolated_rate_limit_state():
    """The rate limiter keeps module-global windows, Redis clients and failure back-off; reset them around every test."""
    from app.middleware import rate_limit

    def reset():
        rate_limit._memory._hits.clear()
        rate_limit._REDIS = rate_limit._ASYNC_REDIS = None
        rate_limit._REDIS_FAILED_UNTIL = rate_limit._ASYNC_REDIS_FAILED_UNTIL = 0.0

    reset()
    yield
    reset()


def pytest_collection_modifyitems(config, items):
    """Mark documented open specs xfail (non-strict) so they stay visible without failing CI."""
    manifest = Path(__file__).with_name("known_open_specs.txt")
    if not manifest.exists():
        return
    open_ids = {line.strip() for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")}
    marker = pytest.mark.xfail(reason="documented open spec: see tests/known_open_specs.txt", strict=False)
    for item in items:
        if item.nodeid in open_ids:
            item.add_marker(marker)
