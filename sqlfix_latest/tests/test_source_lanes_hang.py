from __future__ import annotations

import threading

from app.integrations.prod.source_lanes import pack_with_lane_reserves


def test_pack_does_not_hang_when_only_a_laneless_source_is_enabled():
    leads = [{"name": f"b{i}", "fingerprint": f"fp{i}", "discovery_quality": i} for i in range(30)]
    out: list = []
    worker = threading.Thread(target=lambda: out.extend(pack_with_lane_reserves(leads, 10, {"osm": True, "maps": False, "web": False, "yelp": False,
                                                                                         "facebook": False, "linkedin": False, "instagram": False})), daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "pack_with_lane_reserves looped forever"
    assert len(out) == 10
