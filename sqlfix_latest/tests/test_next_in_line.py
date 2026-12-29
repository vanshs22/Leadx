from app.integrations.prod import crm_known, free_discovery


async def test_delivered_businesses_do_not_use_up_the_limit(monkeypatch):
    rows = [{"name": f"Alpha Roofing {i}", "city": "Austin", "phone": f"+1512555{i:04d}"} for i in range(6)]

    async def source(industry, location):
        return [dict(r) for r in rows]

    async def alive(found, stats=None):
        return found
    monkeypatch.setattr(free_discovery, "SOURCES", {"osm": source})
    monkeypatch.setattr(free_discovery, "drop_dead_domains", alive)
    first = await free_discovery.discover_free("roofer", "Austin", only=("osm",), limit=3)
    done = crm_known.keys_of(first)
    streamed = []

    async def on_rows(batch):
        streamed.extend(batch)
    second = await free_discovery.discover_free("roofer", "Austin", only=("osm",), limit=3, skip=done, on_rows=on_rows)
    assert len(second) == 3 and not {r["name"] for r in first} & {r["name"] for r in second}
    assert sorted(r["name"] for r in streamed) == sorted(r["name"] for r in second)


def test_delivered_lookup_reads_the_shared_lead_table(monkeypatch):
    from app.memory import supabase_client
    asked = []

    class Query:
        def __getattr__(self, name):
            def step(*args, **kwargs):
                asked.append((name, args))
                return self
            return step

        def execute(self):
            return type("R", (), {"data": [{"leads_global": {"name": "Alpha Roofing", "city": "Austin", "phone_e164": "+15125550001"}}]})()
    monkeypatch.setattr(supabase_client, "get_supabase", lambda: type("S", (), {"table": lambda self, t: Query()})())
    keys = crm_known.delivered_keys("t1")
    assert keys & crm_known.keys_of([{"name": "Other Name", "phone": "(512) 555-0001"}])
    assert ("eq", ("tenant_id", "t1")) in asked
