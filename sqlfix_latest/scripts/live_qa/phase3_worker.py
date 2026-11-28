"""Production-path pipeline test: API enqueues, the real worker code claims and runs the job, then we inspect job + run rows.
usage: phase3_worker.py TARGET INDUSTRY "City, ST" CAP_SECONDS"""
import asyncio, json, logging, os, sys, time
import httpx

sys.path.insert(0, ".")
sys.path.insert(0, "scripts/live_qa/.state")
target, industry, loc, cap = int(sys.argv[1]), sys.argv[2], sys.argv[3], float(sys.argv[4])
label = sys.argv[5] if len(sys.argv) > 5 else "w1"
logging.basicConfig(level=logging.INFO, filename=f"scripts/live_qa/.state/{label}.log", filemode="w", format="%(asctime)s.%(msecs)03d %(name)s %(message)s", datefmt="%H:%M:%S")
for n in ("httpx", "httpcore", "hpack", "urllib3", "asyncio"):
    logging.getLogger(n).setLevel(logging.WARNING)

from fastapi.testclient import TestClient
from app.app_service import app as fastapi_app
from app.integrations.prod import jobs
import importlib
importlib.import_module('app.integrations.prod.job_handlers')  # registers handlers
worker = importlib.import_module('app.worker')

SB, SK = os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"]
H = {"apikey": SK, "Authorization": "Bearer " + SK}
st = json.load(open("scripts/live_qa/.state/state.json"))
tid = st["tenant_ids"]["B"]


def rest(path):
    return httpx.get(f"{SB}/rest/v1/{path}", headers=H, timeout=30).json()


tok = httpx.post(f"{SB}/auth/v1/token?grant_type=password", headers={"apikey": os.environ["SUPABASE_ANON_KEY"]}, json={"email": st["admin_email"], "password": st["pw"]}, timeout=30).json()["access_token"]
body = {"tenant_id": tid, "industry": industry, "locations": [loc], "target_new_leads": target, "limit_per_location": max(target, 10), "deliver": False,
        "include_linkedin": False, "include_instagram": False, "include_yelp": False, "include_facebook": False, "include_web": False, "include_maps": False,
        "campaign_mode": "fast_target", "max_cells_per_run": 6, "target_metric": "assigned"}
t0 = time.time()
with TestClient(fastapi_app, raise_server_exceptions=False) as c:
    r = c.post("/leads/v2/pipeline/run", headers={"Authorization": f"Bearer {tok}"}, json=body)
print("ENQUEUE", r.status_code, r.text[:200], f"{time.time()-t0:.1f}s")
rid = r.json().get("run_id")
print("RUN ROW AT ENQUEUE", {k: (rest(f"pipeline_runs?select=*&id=eq.{rid}") or [{}])[0].get(k) for k in ("status", "assigned")})

wid = worker._worker_id()  # the lease-renewal thread renews as this id, so the claim must use it
claimed = None
for _ in range(20):
    claimed = jobs.claim_next(wid)
    if claimed:
        break
    time.sleep(1)
print("CLAIM", bool(claimed), (claimed or {}).get("id") == rid)


async def go():
    t = time.time()
    try:
        await asyncio.wait_for(worker._run_one(claimed), cap)
        print(f"WORKER FINISHED in {time.time()-t:.1f}s")
    except asyncio.TimeoutError:
        print(f"WORKER HIT CAP {cap:.0f}s (job left running; lease will expire)")


if claimed:
    asyncio.run(go())
job = (rest(f"jobs?select=*&id=eq.{rid}") or [{}])[0]
run = (rest(f"pipeline_runs?select=*&id=eq.{rid}") or [{}])[0]
print("JOB", {k: job.get(k) for k in ("status", "attempts", "locked_by", "error", "finished_at")})
print("RUN", {k: run.get(k) for k in ("status", "discovered", "enriched", "gated_ok", "assigned", "delivered", "finished_at")})
print("RUN_META", json.dumps(run.get("meta") or {})[:500])
asg = rest(f"lead_assignments?select=id,lead_id,tier,status,delivery_status&tenant_id=eq.{tid}&order=created_at.desc&limit=20")
print("ASSIGNMENTS", len(asg) if isinstance(asg, list) else asg)
cards = rest(f"crm_lead_cards?select=*&tenant_id=eq.{tid}&order=created_at.desc&limit=20")
if isinstance(cards, list) and cards:
    print("CARD COLUMNS", sorted(cards[0])[:30])
    for x in cards[:10]:
        print("  -", str(x.get("company_name") or x.get("name"))[:32].ljust(32), "|", str(x.get("phone_e164") or x.get("phone_normalized") or "-")[:16].ljust(16), "|", str(x.get("email") or "-")[:30].ljust(30), "|", x.get("tier"), x.get("score"))
print("TOTAL", f"{time.time()-t0:.1f}s", "| log:", f"scripts/live_qa/.state/{label}.log")
