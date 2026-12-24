import asyncio

from app.integrations.prod import contact_verification_mesh as mesh
from app.integrations.prod import deferred_enrichment as de
from app.integrations.prod import lead6_runtime
from app.layers import enrichment_layer, persistence_layer


def _verifier(monkeypatch, verdicts, asked):
    async def verify(email, providers=None, *, allow_paid=True):
        asked.append(email)
        status = verdicts[email]
        return {"canonical": {"status": status, "confidence": 95}, "observations": [{"provider": "local", "tier": 0, "status": status}]}
    monkeypatch.setattr(mesh, "verify_email", verify)


def _saved(monkeypatch):
    saved = []

    async def save(*args):
        saved.append(args)
    monkeypatch.setattr(persistence_layer, "save_email_verdict", save)
    return saved


def test_a_dead_first_address_falls_back_to_another_one(monkeypatch):
    asked: list = []
    _verifier(monkeypatch, {"old@acme.com": "invalid", "hello@acme.com": "valid"}, asked)
    saved = _saved(monkeypatch)
    lead = {"id": "l1", "website": "https://acme.com", "email": "old@acme.com", "emails": ["old@acme.com", "hello@acme.com", "third@acme.com"]}
    ok, _ = asyncio.run(lead6_runtime.final_verify_for_delivery(lead, {"contact_requirement": "email"}))
    assert ok and lead["email"] == "hello@acme.com"
    assert asked == ["old@acme.com", "hello@acme.com"]  # stops at the first good one
    assert saved == [("l1", "hello@acme.com", True)]


def test_all_dead_addresses_reject_and_are_stored_as_dead(monkeypatch):
    asked: list = []
    _verifier(monkeypatch, {"a@acme.com": "invalid", "b@acme.com": "invalid"}, asked)
    saved = _saved(monkeypatch)
    lead = {"id": "l1", "website": "https://acme.com", "email": "a@acme.com", "emails": ["b@acme.com"]}
    ok, reason = asyncio.run(lead6_runtime.final_verify_for_delivery(lead, {"contact_requirement": "email"}))
    assert not ok and reason == "failed_final_verification"
    assert saved == [("l1", "b@acme.com", False)]


def test_deferred_enrichment_queues_only_deferred_leads_in_groups(monkeypatch):
    from app.integrations.prod import jobs
    sent = []
    monkeypatch.setattr(jobs, "submit", lambda kind, payload, **kw: sent.append((kind, len(payload["lead_ids"]), kw["idempotency_key"])))
    leads = [{"id": f"l{n}", "website": "https://a.example", "enrichment_deferred": True} for n in range(60)]
    leads += [{"id": "x", "website": "https://a.example"}, {"id": "y", "enrichment_deferred": True}]
    assert de.queue("t1", "r1", leads) == 60
    assert [(k, n) for k, n, _ in sent] == [("leads.enrich_deferred", 50), ("leads.enrich_deferred", 10)]
    assert len({key for *_, key in sent}) == 2


def test_deferred_enrichment_keeps_delivered_contact_when_crawl_fails_or_finds_a_dead_email(monkeypatch):
    stored = {}
    monkeypatch.setattr(de, "_load", lambda tenant, ids: [{"id": "good", "email": "hi@good.com"}, {"id": "dead", "email": "hi@dead.com"}, {"id": "fail", "email": "hi@fail.com"}, {"id": "known", "_already_read": True}])
    _verifier(monkeypatch, {"new@good.com": "valid", "new@dead.com": "invalid"}, [])

    async def enrich(leads, **kw):
        return [{**x, "enrichment_ok": x["id"] != "fail", "email": f"new@{x['id']}.com", "owner_name": "Ana Diaz"} for x in leads]

    async def save(lead_id, lead):
        stored[lead_id] = lead
    monkeypatch.setattr(enrichment_layer, "enrich", enrich)
    monkeypatch.setattr(persistence_layer, "upsert_enrichment", save)
    out = asyncio.run(de.run({"tenant_id": "t1", "lead_ids": ["good", "dead", "fail", "known", "other-tenant"]}))
    assert out == {"ok": True, "enriched": 2, "failed": 1, "reused": 1, "skipped": 1}
    assert stored["good"]["email"] == "new@good.com" and stored["dead"]["email"] == "hi@dead.com" and "fail" not in stored


def test_a_website_read_lately_for_another_customer_is_not_read_again(fake_supabase, monkeypatch):
    from datetime import datetime, timedelta, timezone
    monkeypatch.setattr("app.memory.supabase_client.get_supabase", lambda: fake_supabase)
    ago = lambda days: (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()  # noqa: E731
    facts = {"fresh": (True, 3), "old": (True, 40), "failed": (False, 3), "never": None}
    fake_supabase.store["lead_assignments"] = [{"tenant_id": "t1", "lead_id": k} for k in facts]
    fake_supabase.store["leads_global"] = [{"id": k, "website": "https://a.example"} for k in facts]
    fake_supabase.store["enrichment"] = [{"lead_id": k, "enrichment_ok": v[0], "extracted_at": ago(v[1])} for k, v in facts.items() if v]
    assert {x["id"] for x in de._load("t1", list(facts)) if x.get("_already_read")} == {"fresh"}


def test_source_health_adds_up_locations_and_keeps_the_error():
    from app.integrations.prod.free_discovery import source_health
    got = source_health([{"overture": {"rows": 5}, "nppes": {"error": "timeout"}, "raw_rows": 5},
                         {"overture": {"rows": 2, "timed_out": True}, "nppes": {"rows": 1}, "raw_rows": 3}])
    assert got["overture"] == {"rows": 7, "errors": 0, "timeouts": 1}
    assert got["nppes"] == {"rows": 1, "errors": 1, "timeouts": 0, "last_error": "timeout"}


def test_recovery_stops_at_the_shorter_deadline(monkeypatch):
    import time
    from app.integrations.prod import alt_recovery

    async def slow(hint):
        await asyncio.sleep(30)
        return []
    monkeypatch.setattr(alt_recovery, "_SOURCES", {"archive": slow})
    t = time.monotonic()
    out = asyncio.run(alt_recovery.recover({"name": "Acme"}, {}, sources="archive", deadline_s=1.5))
    assert time.monotonic() - t < 5 and out["found"] == {}
