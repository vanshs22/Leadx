from app.integrations.prod.agent_registry import FULL_AGENT_REGISTRY
from app.integrations.prod.agent_team import TEAM, overview


def test_every_old_agent_is_the_tool_of_exactly_one_of_six():
    tools = [t for _, _, ts in TEAM.values() for t in ts]
    assert len(TEAM) == 6 and sorted(tools) == sorted(set(FULL_AGENT_REGISTRY) - {"gtm"})  # gtm runs whole missions


def test_limits_approval_and_proof():
    cards = {c["id"]: c for c in overview([{"agent_id": "crm", "id": "new", "status": "failed", "error": "x"}, {"agent_id": "crm", "id": "old", "status": "done"}])}
    assert cards["writer"]["needs_approval"] and not cards["researcher"]["needs_approval"]
    assert cards["follow_up"]["limits"]["max_cost"] == sum(FULL_AGENT_REGISTRY[t]["max_cost"] for t in TEAM["follow_up"][2])
    assert [(p["tool"], p["id"], p["status"]) for p in cards["follow_up"]["proof"]] == [("crm", "new", "failed")]
    assert cards["analyst"]["proof"] == []
