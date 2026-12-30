"""The prices and lead numbers customers see are the ones the server enforces."""
import re
from pathlib import Path

from app.core.plans import LEAD_PACKS, PLANS

ROOT = Path(__file__).resolve().parents[1]


def test_portal_plan_table_equals_server_plans():
    text = (ROOT / "lead-crm-portal/lib/plans.ts").read_text(encoding="utf-8")
    shown = {k: tuple(map(int, v)) for k, *v in re.findall(
        r'key: "(\w+)", name: "\w+", price: (\d+), annual: (\d+), list: (\d+), verified: (\d+), proven: (\d+)', text)}
    assert shown == {k: (p["price_monthly"], p["price_annual"], p["list_leads_per_month"], p["leads_per_month"], p["proven_leads_per_month"]) for k, p in PLANS.items()}
    packs = {k: int(usd) for k, usd in re.findall(r'key: "(\w+)", name: "[^"]+", usd: (\d+)', text)}
    assert packs == {k: p["USD"] for k, p in LEAD_PACKS.items()}
