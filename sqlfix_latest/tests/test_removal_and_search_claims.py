"""A removed person stays removed, nobody else is touched, and paid searches stay inside the operator's limits."""
import asyncio
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.integrations.prod import data_rights, public_registers, routes, suppression
from app.integrations.prod.bulk_orders import to_lead
from app.layers import persistence_layer

LOCK = threading.Lock()


class Table:
    """A table with the few PostgREST calls these paths use. Each command is atomic, as in the database."""
    def __init__(self, rows):
        self.rows, self.tests, self.change, self.new = rows, [], None, None
        self.skip, self.page, self.keys = False, None, ()

    def select(self, *_, **__):
        return self

    order = limit = select

    def range(self, a, b):
        self.page = slice(a, b + 1)
        return self

    def update(self, change):
        self.change = change
        return self

    def insert(self, rows):
        self.new = rows if isinstance(rows, list) else [rows]
        return self

    def upsert(self, rows, on_conflict="", ignore_duplicates=False):
        self.keys, self.skip = on_conflict.split(","), ignore_duplicates
        return self.insert(rows)

    def _where(self, column, test):
        def value(r):
            field, _, inner = column.partition("->>")
            return (r.get(field) or {}).get(inner) if inner else r.get(field)
        self.tests.append(lambda r: test(value(r)))
        return self

    def eq(self, column, value):
        return self._where(column, lambda v: v == value)

    ilike = eq

    def match(self, wanted):
        for k, v in wanted.items():
            self.eq(k, v)
        return self

    def in_(self, column, values):
        return self._where(column, lambda v: v in values)

    def is_(self, column, _):
        return self._where(column, lambda v: v is None)

    def gte(self, column, value):
        return self._where(column, lambda v: v is not None and v >= value)

    def execute(self):
        with LOCK:
            if self.new is not None:
                out = []
                for row in self.new:
                    old = next((r for r in self.rows if self.keys and all(r.get(k) == row.get(k) for k in self.keys)), None)
                    if old and self.skip:
                        continue
                    if old:
                        old.update(row)
                    else:
                        old = {"id": str(uuid4()), **row}
                        self.rows.append(old)
                    out.append(dict(old))
                return SimpleNamespace(data=out)
            hit = [r for r in self.rows if all(t(r) for t in self.tests)]
            for r in hit:
                r.update(self.change or {})
            return SimpleNamespace(data=[dict(r) for r in (hit[self.page] if self.page else hit)])


@pytest.fixture
def db(monkeypatch):
    tables = {}
    sb = SimpleNamespace(table=lambda name: Table(tables.setdefault(name, [])))
    monkeypatch.setattr("app.memory.supabase_client.get_supabase", lambda: sb)
    for module in (data_rights, suppression, persistence_layer):
        monkeypatch.setattr(module, "get_supabase", lambda: sb)
    return tables


def oak(db, shared="jane@oak.com", **enrichment):
    db["leads_global"] = [{"id": "a", "email": shared, "raw_data": {"owner_title": "Owner", "owner_title_of": "Jane Roe", "country": "US"}}]
    db["lead_assignments"] = [{"tenant_id": "t", "lead_id": "a"}]
    db["enrichment"] = [{"lead_id": "a", "email": None, "emails": [], "owner_name": "Jane Roe", "decision_makers": [], **enrichment}]


def erase(email):
    assert asyncio.run(data_rights.delete_contact_pii("t", email))["ok"]


def test_an_address_held_only_on_the_shared_record_is_cleared_for_the_holder_only(db):
    oak(db)
    db["leads_global"].append({"id": "b", "email": "jane@oak.com"})
    erase("jane@oak.com")
    a, b = db["leads_global"]
    assert a["email"] is None and "Jane" not in str(a) and db["enrichment"][0]["owner_name"] is None
    assert b["email"] == "jane@oak.com"


def test_a_removed_owner_does_not_come_back_from_a_register_or_a_website(db):
    oak(db)
    erase("jane@oak.com")
    routes._save_owners(SimpleNamespace(table=lambda n: Table(db[n])), [{"lead_id": "a", "owner_name": "JANE A. ROE"}])
    assert db["enrichment"][0]["owner_name"] is None
    found = to_lead({"id": "1", "name": "Oak Dental", "phone": "+15124739500", "owner_name": "Jane Roe", "owner_title": "Owner"}, "dentist", "US")
    assert "owner_title_of" not in persistence_layer._merged(db["leads_global"][0], found)["raw_data"]
    read = {"owner_name": "Jane Roe", "email": "jane@oak.com", "emails": ["jane@oak.com", "info@oak.com"], "enrichment_ok": True,
            "raw_extraction": {"people": [{"name": "Jane Roe"}, {"name": "Bob Lee", "title": "Dentist"}], "email_guess": "jane.roe@oak.com"}}
    for save in (lambda x: persistence_layer.upsert_enrichment("a", x), lambda x: persistence_layer.upsert_enrichment_batch([("a", x)])):
        asyncio.run(save(dict(read)))
        row = db["enrichment"][0]
        assert (row["owner_name"], row["email"], row["emails"]) == (None, None, ["info@oak.com"])
        assert row["raw_extraction"] == {"people": [{"name": "Bob Lee", "title": "Dentist"}]}
    routes._save_owners(SimpleNamespace(table=lambda n: Table(db[n])), [{"lead_id": "a", "owner_name": "Bob Lee"}])
    assert db["enrichment"][0]["owner_name"] == "Bob Lee"  # a new owner is still learned


def test_an_unsubscribed_guess_is_not_stored(db):
    oak(db)
    db["global_opt_out"] = [{"email": "jane.roe@oak.com", "reason": "requested"}]
    asyncio.run(persistence_layer.upsert_enrichment("a", {"owner_name": "Jane Roe", "raw_extraction": {"email_guess": "jane.roe@oak.com"}}))
    assert db["enrichment"][0]["raw_extraction"] == {} and db["enrichment"][0]["owner_name"] == "Jane Roe"


def test_nothing_is_saved_when_the_removal_list_cannot_be_read(db, monkeypatch):
    oak(db)

    def down(*_):
        raise OSError("down")

    monkeypatch.setattr(suppression, "opted_out_emails", down)
    asyncio.run(persistence_layer.upsert_enrichment("a", {"owner_name": "Other Name"}))
    assert db["enrichment"][0]["owner_name"] == "Jane Roe"


def test_a_shared_address_removes_no_person(db):
    team = [{"name": "Jane Roe", "title": "Owner"}, {"name": "Bob Lee", "email": "bob@oak.com"}]
    oak(db, "info@oak.com", email="info@oak.com", decision_makers=[{"name": "Jane Roe"}], raw_extraction={"people": team})
    db["contacts"] = [{"id": "c", "tenant_id": "t", "email": "info@oak.com", "full_name": "Jane Roe"}]
    erase("info@oak.com")
    row = db["enrichment"][0]
    assert (row["email"], row["owner_name"], row["decision_makers"], row["raw_extraction"]) == (None, "Jane Roe", [{"name": "Jane Roe"}], {"people": team})
    row["email"] = "bob@oak.com"
    erase("bob@oak.com")
    assert row["owner_name"] == "Jane Roe" and row["raw_extraction"] == {"people": team[:1]}


def test_the_export_and_lead_screen_hide_a_guess_opted_out_later(db, monkeypatch):
    from app.api.prod import bulk_orders_api
    from app.crm import crm_api
    db["global_opt_out"] = [{"email": "jane@oak.com", "reason": "requested"}]
    rows = [{"company": "Oak", "email_guess_unverified": "jane@oak.com"}, {"company": "Elm", "email_guess_unverified": "bob@elm.com"}]
    rpc = SimpleNamespace(rpc=lambda *a: SimpleNamespace(execute=lambda: SimpleNamespace(data=rows)))
    monkeypatch.setattr(bulk_orders_api.bulk_orders, "_sb", lambda: rpc)

    async def read():
        return "".join([part async for part in bulk_orders_api._csv("t")])

    text = asyncio.run(read())
    assert "jane@oak.com" not in text and "bob@elm.com" in text
    oak(db, None, raw_extraction={"email_guess": "jane@oak.com"})
    db["lead_assignments"][0]["id"] = "x"
    monkeypatch.setattr(crm_api, "_sb", lambda: SimpleNamespace(table=lambda n: Table(db.setdefault(n, []))))
    sync = getattr(crm_api.lead_detail, "__wrapped__", crm_api.lead_detail)
    for address, shown in (("jane@oak.com", None), ("jane.roe@oak.com", "jane.roe@oak.com")):
        db["enrichment"][0]["raw_extraction"] = {"email_guess": address}
        assert sync("t", "x")["lead"]["email_guess_unverified"] == shown


def test_paid_connectors_stay_off_when_paid_calls_are_off(monkeypatch):
    async def catalog(*_):
        raise AssertionError("a paid provider was called")

    monkeypatch.setenv("LEADX_PAID_FALLBACK", "never")
    monkeypatch.setattr(routes, "_done_searches", lambda *_: (_ for _ in ()).throw(AssertionError("looked for work")))
    monkeypatch.setattr("app.integrations.prod.discovery_catalog.discover_connector_catalog", catalog)
    assert asyncio.run(routes.paid_connectors("dentist", "US", "TX", "Austin")) == []


@pytest.fixture
def searches(db, monkeypatch):
    ran = []

    async def has_key(_):
        return True

    async def nothing(*_, **__):
        return []

    async def serper(query, *_, **__):
        ran.append(query)
        await asyncio.sleep(0.05)
        return []

    monkeypatch.delenv("SEARXNG_URL", raising=False)
    monkeypatch.setattr(routes, "has_key", has_key)
    monkeypatch.setattr(routes, "searxng_search", nothing)
    monkeypatch.setattr(routes, "serper_search", serper)
    monkeypatch.setattr(routes, "_read_lists", nothing)
    return ran


@pytest.mark.parametrize("allowed,env", [(False, "1"), (True, "0")])
def test_an_empty_free_search_does_not_turn_into_a_paid_one(searches, monkeypatch, allowed, env):
    monkeypatch.setenv("SEARXNG_URL", "http://searx.test")
    monkeypatch.setenv("LEADX_SEARCH_PAID_FALLBACK", env)
    asyncio.run(routes.search_location("dentist", "Austin, TX", allow_paid_fallback=allowed))
    assert searches == []


def test_the_paid_search_switch_works_without_searxng_too(searches, monkeypatch):
    assert asyncio.run(routes.search_ready())
    monkeypatch.setenv("LEADX_SEARCH_PAID_FALLBACK", "0")
    assert not asyncio.run(routes.search_ready())


@pytest.mark.parametrize("towns", [("Austin", "Austin"), ("Austin", "Dallas", "Waco")])
def test_orders_at_the_same_time_stay_under_the_limit_and_never_repeat_a_search(searches, monkeypatch, towns):
    monkeypatch.setenv("LEADX_SEARCH_MONTHLY_LIMIT", "50")

    async def together():
        await asyncio.gather(*(routes.search_lanes("dentist", "US", "TX", town) for town in towns))

    for _ in range(3):
        asyncio.run(together())
    assert 0 < len(searches) <= 50 and len(set(searches)) == len(searches)


def test_a_failed_search_is_given_back_and_a_crashed_claim_is_held(db, searches, monkeypatch):
    async def down(*_, **__):
        raise RuntimeError("no credit")

    works = routes.serper_search
    monkeypatch.setattr(routes, "serper_search", down)
    asyncio.run(routes.search_lanes("dentist", "US", "TX", "Austin"))
    rows = db["global_discovery_coverage"]
    assert len(rows) == 40 and not any(r["exhausted"] or r["calls"] for r in rows)
    monkeypatch.setattr(routes, "serper_search", works)
    asyncio.run(routes.search_lanes("dentist", "US", "TX", "Austin"))
    assert len(searches) == 40 and all(r["exhausted"] and r["calls"] == 1 for r in rows)
    rows[0].update(exhausted=False, last_error=routes.CLAIMED)
    first = rows[0]["query_key"]
    assert first not in {q.lower() for q in routes._claim_searches("dentist", "Austin, TX", [first], 1, 0)}
    rows[0]["last_run_at"] = "2020-01-01T00:00:00+00:00"
    assert routes._claim_searches("dentist", "Austin, TX", [first], 1, 0) == [first]


def test_a_carriers_street_is_not_kept(monkeypatch):
    async def socrata(*_):
        return [{"dot_number": "7", "legal_name": "ROE HAULING", "phone": "5125550101", "phy_street": "12 HOME LN", "phy_city": "AUSTIN",
                 "phy_state": "TX", "phy_zip": "78701"}]

    monkeypatch.setattr(public_registers, "_socrata", socrata)
    (row,) = asyncio.run(public_registers.register_places("trucking", "US", "TX", "Austin"))
    assert "home" not in str(row).lower() and (row["city"], row["region"], row["postcode"]) == ("Austin", "TX", "78701")
