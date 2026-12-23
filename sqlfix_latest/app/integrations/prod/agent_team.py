"""Six agents a customer can understand. Each has a goal and uses the existing agents as its tools.

Limits are the sums of its tools' limits. Proof is the latest run of each tool for this customer.
"""
from __future__ import annotations

from app.integrations.prod.agent_registry import FULL_AGENT_REGISTRY

TEAM: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "finder": ("Finder", "Find businesses that match what you sell.",
               ("prospecting", "discovery_planner", "source_router", "identity_resolution", "routing")),
    "researcher": ("Researcher", "Fill in each business: people, contacts and reasons to get in touch.",
                   ("enrichment", "research", "web_research", "contact_finder", "email_finder", "social_intelligence", "signal", "intent", "trigger")),
    "checker": ("Checker", "Check that contacts work, the business fits and you may contact it.",
                ("verification", "data_quality", "compliance", "deliverability", "icp", "qualification")),
    "writer": ("Writer", "Draft messages from the evidence, for you to approve.", ("outreach", "personalization")),
    "follow_up": ("Follow-up", "Keep tasks, records and deals from going stale.", ("crm", "crm_hygiene", "deal")),
    "analyst": ("Analyst", "Show what is working and what each lead costs.",
                ("revenue", "learning", "campaign_optimizer", "cost_optimizer", "experiment")),
}


# What the Run button does: (tool, works on leads, input). Ten newest leads at most, never a paid provider.
# Finder has no button here: finding is an order, which has its own screen and allowance.
MAX_LEADS = 10
RUN: dict[str, tuple[str, bool, dict]] = {
    "researcher": ("research", True, {"allow_paid": False}),
    "checker": ("qualification", True, {}),
    "writer": ("outreach", True, {"delivery_channel": "email", "ai_copy": False}),  # drafts wait for approval
    "follow_up": ("crm", False, {}),
    "analyst": ("revenue", False, {}),
}


def overview(runs: list[dict]) -> list[dict]:
    """``runs`` newest first, as ``agent_runtime.list_runs`` returns them."""
    latest: dict[str, dict] = {}
    for run in runs:
        latest.setdefault(str(run.get("agent_id")), run)
    out = []
    for key, (name, goal, tools) in TEAM.items():
        contracts = [FULL_AGENT_REGISTRY[t] for t in tools]
        out.append({"id": key, "name": name, "goal": goal, "tools": list(tools),
                    "limits": {"max_cost": sum(c["max_cost"] for c in contracts), "max_duration_seconds": sum(c["max_duration_seconds"] for c in contracts)},
                    "needs_approval": any(c.get("needs_approval") for c in contracts),
                    "can_run": key in RUN, "max_leads": MAX_LEADS if key in RUN and RUN[key][1] else 0,
                    "proof": [{"tool": t, **{k: latest[t].get(k) for k in ("id", "status", "finished_at", "error")}} for t in tools if t in latest]})
    return out
