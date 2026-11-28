import sys, logging; sys.path.insert(0, "."); logging.disable(logging.CRITICAL)
from app.memory.supabase_client import get_supabase
from app.integrations.prod import jobs
sb = get_supabase()
qa = {t["id"] for t in sb.table("tenants").select("id").like("name", "QA-LIVE-%").execute().data}
for _ in range(3):
    act = [j for j in sb.table("jobs").select("id,tenant_id").in_("status", ["running", "queued", "cancel_requested"]).execute().data if j["tenant_id"] in qa]
    if not act: break
    for j in act:
        try: jobs.cancel_job(j["id"], actor="qa", reason="qa_cleanup")
        except Exception: pass   # cancel_job changes the row, then can raise on the operation record
left = [j for j in sb.table("jobs").select("id,tenant_id").in_("status", ["running", "queued", "cancel_requested"]).execute().data if j["tenant_id"] in qa]
print("QA active jobs after reset:", len(left))
