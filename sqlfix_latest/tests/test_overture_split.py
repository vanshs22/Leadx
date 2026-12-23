from app.integrations.prod import open_data


async def test_a_full_area_is_split_until_nothing_is_cut_off(monkeypatch):
    places = [{"id": str(i), "name": f"B{i}", "lat": (i % 4) + 0.5, "lon": (i // 4) + 0.5} for i in range(16)]

    def query(release, bbox, terms, limit, min_conf):
        south, west, north, east = bbox
        return [p for p in places if south <= p["lat"] <= north and west <= p["lon"] <= east][:limit]

    async def release():
        return "2026-01-01.0"
    monkeypatch.setattr(open_data, "_query", query)
    monkeypatch.setattr(open_data, "latest_release", release)
    monkeypatch.setattr(open_data, "taxonomy_terms", lambda _: ["x"])
    monkeypatch.setenv("OVERTURE_MAX_ROWS", "5")
    out = await open_data.overture_places("x", "nowhere", bbox=(0, 0, 4, 4))
    assert sorted(int(r["id"].split(":")[1]) for r in out) == list(range(16))
