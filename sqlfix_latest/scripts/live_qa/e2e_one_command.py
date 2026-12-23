"""Runs the three one-command helper scripts for real: preflight against live Supabase, then seed through a live in-process API, then the banner."""
import os, sys, tempfile, threading, time
sys.path.insert(0, "/projects/sandbox/Leadx/sqlfix_latest")
sys.path.insert(0, "/projects/sandbox/Leadx/sqlfix_latest/scripts")
os.chdir("/projects/sandbox/Leadx/sqlfix_latest")
state = tempfile.mkdtemp(prefix="leadx_state_")
os.environ["LEADX_STATE_DIR"] = state
os.environ["SUPABASE_SERVICE_ROLE_KEY"] = os.environ["SUPABASE_SERVICE_KEY"]

import leadx_setup, leadx_seed, leadx_banner  # noqa: E402
print("== setup ==")
rc = leadx_setup.main(os.environ)
print("setup exit", rc)
print("secrets file keys:", [l.split("=")[0] for l in open(os.path.join(state, "secrets.env")).read().splitlines()])
print("== second setup run keeps secrets ==")
before = open(os.path.join(state, "secrets.env")).read()
leadx_setup.main(os.environ)
print("unchanged:", before == open(os.path.join(state, "secrets.env")).read())

print("== start API in-process ==")
import logging; logging.disable(logging.CRITICAL)
import uvicorn
from app.app_service import app
cfg = uvicorn.Config(app, host="127.0.0.2", port=8000, log_level="critical")
server = uvicorn.Server(cfg)
threading.Thread(target=server.run, daemon=True).start()
import httpx
for _ in range(60):
    try:
        if httpx.get("http://127.0.0.2:8000/health/live", timeout=2).status_code == 200:
            break
    except Exception:
        time.sleep(1)
print("api live")
leadx_seed.API = "http://127.0.0.2:8000"
print("== seed ==")
rc = leadx_seed.main(os.environ)
print("seed exit", rc)
print("== seed again (idempotent) ==")
print("second seed exit", leadx_seed.main(os.environ))
print("== banner without tunnel ==")
leadx_banner.main.__globals__["os"].environ["LEADX_TUNNEL"] = "0"
leadx_banner.main()
server.should_exit = True
