"""What the outreach achieved for each need: who we wrote to, who answered, who booked and who bought."""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends

from app.memory.supabase_client import get_supabase
from app.middleware.auth import TenantContext, assert_tenant_match, require_tenant

router = APIRouter(prefix="/crm", tags=["results"])


def _sb():
    return get_supabase()


def _for(table: str, columns: str, tenant_id: str, ids: list[str], column: str = "assignment_id") -> list[dict]:
    rows: list[dict] = []
    for i in range(0, len(ids), 200):  # a longer id list does not fit in one request address
        rows += _sb().table(table).select(columns).eq("tenant_id", tenant_id).in_(column, ids[i:i + 200]).limit(5000).execute().data or []
    return rows


@router.get("/{tenant_id}/results-by-need")
def results_by_need(tenant_id: UUID, ctx: TenantContext = Depends(require_tenant)):
    assert_tenant_match(ctx, tenant_id)
    tid = str(tenant_id)
    campaigns = [c["id"] for c in _sb().table("autonomous_campaigns").select("id").eq("tenant_id", tid).limit(200).execute().data or []]
    if not campaigns:
        return {"needs": []}
    # shortcut: the newest 5,000 first emails, summed in SQL once a workspace passes that
    copies = (_sb().table("campaign_email_copies").select("assignment_id,evidence,created_at").in_("campaign_id", campaigns).eq("step_number", 1)
              .order("created_at", desc=True).limit(5000).execute().data or [])
    need_of = {str(c["assignment_id"]): (c.get("evidence") or {}).get("need") for c in copies if (c.get("evidence") or {}).get("need")}
    ids = list(need_of)
    sent = {str(r["assignment_id"]) for r in _for("email_sends", "assignment_id,status", tid, ids) if r.get("status") == "sent"}
    replies = _for("email_replies", "assignment_id,category", tid, ids)
    found = {
        "replied": {str(r["assignment_id"]) for r in replies if r.get("category") != "opt_out"},
        "positive": {str(r["assignment_id"]) for r in replies if r.get("category") == "positive"},
        "calls": {str(r["assignment_id"]) for r in _for("lead_tasks", "assignment_id,description", tid, ids) if str(r.get("description") or "").startswith("cal:")},
        "won": {str(r["id"]) for r in _for("lead_assignments", "id,status", tid, ids, "id") if r.get("status") == "won"},
    }
    rows = []
    for need in sorted({need_of[a] for a in sent}):
        wrote = {a for a in sent if need_of[a] == need}
        rows.append({"need": need, "sent": len(wrote), **{key: len(wrote & who) for key, who in found.items()}})
    return {"needs": sorted(rows, key=lambda r: -r["sent"])}
