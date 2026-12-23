"""Wrap httpx transports to record every outbound call (host, path, duration) for a run."""
import time, collections, httpx, json, atexit
CALLS = []
_orig_send = httpx.Client.send
_orig_asend = httpx.AsyncClient.send
def _rec(req, t0, status):
    CALLS.append((req.url.host, req.url.path.split("?")[0][:60], round(time.time() - t0, 3), status, round(t0, 2)))
def send(self, request, **kw):
    t0 = time.time()
    try:
        r = _orig_send(self, request, **kw); _rec(request, t0, r.status_code); return r
    except Exception:
        _rec(request, t0, "ERR"); raise
async def asend(self, request, **kw):
    t0 = time.time()
    try:
        r = await _orig_asend(self, request, **kw); _rec(request, t0, r.status_code); return r
    except Exception:
        _rec(request, t0, "ERR"); raise
httpx.Client.send = send
httpx.AsyncClient.send = asend
def report(path):
    by = collections.defaultdict(lambda: [0, 0.0, 0])
    for host, p, d, s, _ in CALLS:
        k = (host.split(".")[0] if "supabase" in host else host, p.split("/")[3] if "/rest/v1/" in p else p[:40])
        by[k][0] += 1; by[k][1] += d; by[k][2] += (s == "ERR" or (isinstance(s, int) and s >= 400))
    rows = sorted(by.items(), key=lambda kv: -kv[1][1])
    with open(path, "w") as f:
        f.write(f"total calls {len(CALLS)}  total call-seconds {sum(c[2] for c in CALLS):.1f}\n")
        for (h, p), (n, secs, bad) in rows[:30]:
            f.write(f"{n:5d} calls {secs:7.1f}s  errors={bad:<4d} {h} {p}\n")
atexit.register(lambda: report("scripts/live_qa/.state/http_report.txt"))

def detail(path, table_substr):
    import collections
    c = collections.Counter()
    for host, p, d, s, t0 in CALLS:
        if table_substr in p:
            c[int(t0 // 30) * 30] += 1
    return c
