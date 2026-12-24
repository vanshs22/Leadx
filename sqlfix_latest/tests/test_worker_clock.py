"""Several workers: each has its own name, and a timed job starts once per interval."""
from app import worker

CRON = [("leads.reverify", 600.0, {}), ("bulk.watch", 300.0, {})]


def test_copies_of_one_worker_have_their_own_names(monkeypatch):
    monkeypatch.setenv("WORKER_ID", "leadx")
    monkeypatch.setattr(worker.socket, "gethostname", lambda: "c1")
    first = worker._worker_id()
    assert first == worker._worker_id()
    monkeypatch.setattr(worker.socket, "gethostname", lambda: "c2")
    assert worker._worker_id() != first


def test_the_shared_clock_decides_and_the_own_clock_is_the_fallback(fake_supabase, monkeypatch):
    monkeypatch.setattr("app.memory.supabase_client.get_supabase", lambda: fake_supabase)
    long_ago = {kind: 0.0 for kind, _, _ in CRON}
    fake_supabase.rpc_returns["leadx_clock_due"] = ["bulk.watch"]
    assert worker._due(CRON, dict(long_ago), 1000.0, set()) == {"bulk.watch"}  # another worker already started the other one
    assert worker._due(CRON, dict(long_ago), 1000.0, {"leads.reverify"}) == {"bulk.watch", "leads.reverify"}

    def broken(*a, **k):
        raise ConnectionError
    monkeypatch.setattr(fake_supabase, "rpc", broken)
    last = {"leads.reverify": 900.0, "bulk.watch": 0.0}
    assert worker._due(CRON, last, 1000.0, set()) == {"bulk.watch"} and last["bulk.watch"] == 1000.0
