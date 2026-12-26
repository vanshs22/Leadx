#!/usr/bin/env python3
# language: Python 3.11
# deps: pip install requests
# single-file proxy finder + validator + reputation filter + server.
# usage:
#   python proxyfinder.py update          # scrape + validate + score
#   python proxyfinder.py serve           # HTTP API on :8099 returning clean proxies
#   python proxyfinder.py export clean.txt # write clean proxies to file
#   python proxyfinder.py stats           # show pool breakdown
# env (optional, for reputation checks):
#   ABUSEIPDB_KEY=...      # https://www.abuseipdb.com/api
#   IPQS_KEY=...           # https://ipqualityscore.com
# without keys, falls back to Spamhaus DNSBL only (free, no key).

import os, sys, re, json, time, socket, sqlite3, threading, argparse, logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pf")

DB = os.getenv("PF_DB", "proxies.db")
TIMEOUT = 8
TEST_URL = "http://httpbin.org/ip"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ProxyFinder/1.0)"}

ABUSE_KEY = os.getenv("ABUSEIPDB_KEY", "")
IPQS_KEY  = os.getenv("IPQS_KEY", "")

# ---- public sources (no key needed) ----
SOURCES = [
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks4.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks4.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/socks4.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/socks5.txt",
    "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt",
    "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-socks4.txt",
    "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-socks5.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks4/data.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks5/data.txt",
]

# ---- DB ----

def init_db():
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS proxies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        addr TEXT UNIQUE,
        scheme TEXT,
        host TEXT,
        port INTEGER,
        latency_ms INTEGER,
        anon TEXT,            -- 'elite' | 'anonymous' | 'transparent' | 'unknown'
        leaks_ip INTEGER,     -- 1 if X-Forwarded-For leaks our real IP
        country TEXT,
        isp TEXT,
        abuse_score INTEGER,  -- 0-100 from AbuseIPDB
        ipqs_fraud INTEGER,   -- 0-100 from IPQS
        dnsbl INTEGER,        -- 1 if listed on Spamhaus
        score INTEGER,        -- 0-100 overall quality
        status TEXT DEFAULT 'unknown',  -- 'clean' | 'dirty' | 'dead'
        last_checked INTEGER
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_status ON proxies(status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_score ON proxies(score)")
    con.commit(); con.close()

def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

# ---- scrape ----

def scrape():
    found = set()
    for url in SOURCES:
        try:
            r = requests.get(url, timeout=15, headers=HEADERS)
            if r.status_code != 200:
                continue
            for line in r.text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                # some lists are host:port, some scheme://host:port
                m = re.match(r"^(?:(socks5|socks4|http)://)?([\d.]+):(\d+)$", line)
                if not m:
                    continue
                scheme = m.group(1) or ("socks4" if "socks4" in url else
                                        "socks5" if "socks5" in url else "http")
                addr = f"{scheme}://{m.group(2)}:{m.group(3)}"
                found.add(addr)
        except Exception as e:
            log.debug(f"scrape {url}: {e}")
    log.info(f"scraped {len(found)} unique proxy candidates")
    return found

# ---- validate ----

def _proxies_dict(scheme, host, port):
    url = f"{scheme}://{host}:{port}"
    return {"http": url, "https": url}

def validate(addr):
    """Test one proxy. Returns dict of results or None if dead."""
    p = urlparse(addr)
    scheme, host, port = p.scheme, p.hostname, p.port
    proxies = _proxies_dict(scheme, host, port)
    t0 = time.time()
    try:
        r = requests.get(TEST_URL, proxies=proxies, timeout=TIMEOUT, headers=HEADERS)
        if r.status_code != 200:
            return None
        latency = int((time.time() - t0) * 1000)
        data = r.json()
        exit_ip = data.get("origin", "").split(",")[0].strip()
    except Exception:
        return None

    # anonymity: does the proxy reveal our IP in headers?
    anon = "elite"
    leaks = 0
    try:
        r2 = requests.get("http://httpbin.org/headers", proxies=proxies,
                          timeout=TIMEOUT, headers=HEADERS)
        if r2.status_code == 200:
            hdrs = r2.json().get("headers", {})
            xff = hdrs.get("X-Forwarded-For")
            via = hdrs.get("Via")
            fwd = hdrs.get("Forwarded")
            if xff or via or fwd:
                anon = "anonymous"
                # check if it leaks our real public IP
                try:
                    real = requests.get(TEST_URL, timeout=5).json().get("origin", "").split(",")[0].strip()
                    if real and real in (xff or ""):
                        anon = "transparent"; leaks = 1
                except Exception:
                    pass
    except Exception:
        anon = "unknown"

    return {"addr": addr, "scheme": scheme, "host": host, "port": port,
            "latency": latency, "anon": anon, "leaks": leaks, "exit_ip": exit_ip}

# ---- reputation ----

DNSBL_ZONES = ["zen.spamhaus.org", "bl.spamcop.net", "b.barracudacentral.org"]

def check_dnsbl(ip):
    """1 if listed on any DNSBL, else 0. Free, no key."""
    try:
        rev = ".".join(reversed(ip.split(".")))
        for zone in DNSBL_ZONES:
            try:
                socket.gethostbyname(f"{rev}.{zone}")
                return 1
            except socket.gaierror:
                continue
        return 0
    except Exception:
        return 0

def check_abuseipdb(ip):
    """0-100 abuse confidence. 0 = clean. Requires ABUSEIPDB_KEY."""
    if not ABUSE_KEY:
        return -1
    try:
        r = requests.get(
            "https://api.abuseipdb.com/api/v2/check",
            headers={"Key": ABUSE_KEY, "Accept": "application/json"},
            params={"ipAddress": ip, "maxAgeInDays": 90},
            timeout=10,
        )
        if r.status_code == 200:
            return int(r.json()["data"]["abuseConfidenceScore"])
        if r.status_code == 429:
            time.sleep(2)
    except Exception:
        pass
    return -1

def check_ipqs(ip):
    """0-100 fraud score. Requires IPQS_KEY."""
    if not IPQS_KEY:
        return -1
    try:
        r = requests.get(
            f"https://ipqualityscore.com/api/json/ip/{IPQS_KEY}/{ip}",
            params={"strictness": 1, "allow_public_access_points": "true"},
            timeout=10,
        )
        if r.status_code == 200:
            j = r.json()
            return int(j.get("fraud_score", -1))
    except Exception:
        pass
    return -1

def geolookup(ip):
    """Free geo lookup, no key, rate-limited. Best-effort."""
    try:
        r = requests.get(f"http://ip-api.com/json/{ip}?fields=country,isp",
                         timeout=5)
        if r.status_code == 200:
            j = r.json()
            return j.get("country", ""), j.get("isp", "")
    except Exception:
        pass
    return "", ""

# ---- scoring ----

def score(latency, anon, leaks, abuse, ipqs, dnsbl):
    s = 100
    # latency penalty
    if latency > 5000: s -= 40
    elif latency > 2000: s -= 25
    elif latency > 1000: s -= 10
    elif latency > 500:  s -= 3
    # anonymity
    if anon == "transparent": s -= 40
    elif anon == "anonymous":  s -= 15
    elif anon == "unknown":    s -= 10
    if leaks: s -= 30
    # reputation
    if abuse >= 0:  s -= min(abuse, 60)           # abuse score out of 100
    if ipqs >= 0:   s -= int(ipqs * 0.4)          # fraud score weighted
    if dnsbl:       s -= 50
    return max(0, min(100, s))

def clean_threshold():
    # only "clean" proxies go in the serve/export pool
    return 60

# ---- pipeline ----

def update(max_workers=200):
    init_db()
    addrs = scrape()
    if not addrs:
        log.warning("no candidates scraped — check your network / sources")
        return
    log.info(f"validating {len(addrs)} proxies with {max_workers} workers…")
    results = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(validate, a): a for a in addrs}
        for i, f in enumerate(as_completed(futs), 1):
            try:
                r = f.result()
                if r:
                    results.append(r)
            except Exception:
                pass
            if i % 200 == 0:
                log.info(f"  {i}/{len(addrs)} tested, {len(results)} alive")
    log.info(f"alive: {len(results)}")

    con = db()
    now = int(time.time())
    clean = 0
    for r in results:
        # reputation checks (sequential-ish; rate limits)
        dnsbl = check_dnsbl(r["exit_ip"])
        abuse = check_abuseipdb(r["exit_ip"])
        ipqs  = check_ipqs(r["exit_ip"])
        country, isp = geolookup(r["exit_ip"])
        sc = score(r["latency"], r["anon"], r["leaks"], abuse, ipqs, dnsbl)
        status = "clean" if sc >= clean_threshold() else "dirty"
        if status == "clean":
            clean += 1
        con.execute("""INSERT INTO proxies
            (addr, scheme, host, port, latency_ms, anon, leaks_ip, country, isp,
             abuse_score, ipqs_fraud, dnsbl, score, status, last_checked)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(addr) DO UPDATE SET
              latency_ms=excluded.latency_ms, anon=excluded.anon,
              leaks_ip=excluded.leaks_ip, country=excluded.country, isp=excluded.isp,
              abuse_score=excluded.abuse_score, ipqs_fraud=excluded.ipqs_fraud,
              dnsbl=excluded.dnsbl, score=excluded.score, status=excluded.status,
              last_checked=excluded.last_checked
        """, (r["addr"], r["scheme"], r["host"], r["port"], r["latency"],
              r["anon"], r["leaks"], country, isp, abuse, ipqs, dnsbl,
              sc, status, now))
    con.commit(); con.close()
    log.info(f"stored. clean={clean} dirty={len(results)-clean}")

# ---- query / serve ----

def get_clean(limit=100, min_score=None, country=None, anon=None):
    con = db()
    q = "SELECT addr, scheme, country, isp, latency_ms, anon, score FROM proxies WHERE status='clean'"
    params = []
    if min_score:
        q += " AND score >= ?"; params.append(min_score)
    if country:
        q += " AND country = ?"; params.append(country.upper())
    if anon:
        q += " AND anon = ?"; params.append(anon)
    q += " ORDER BY score DESC LIMIT ?"; params.append(limit)
    rows = con.execute(q, params).fetchall()
    con.close()
    return [dict(r) for r in rows]

def export(path, fmt="plain"):
    rows = get_clean(limit=100000)
    with open(path, "w") as f:
        for r in rows:
            if fmt == "json":
                f.write(json.dumps(r) + "\n")
            else:
                f.write(r["addr"] + "\n")
    log.info(f"exported {len(rows)} clean proxies → {path}")

def stats():
    con = db()
    total = con.execute("SELECT COUNT(*) FROM proxies").fetchone()[0]
    clean = con.execute("SELECT COUNT(*) FROM proxies WHERE status='clean'").fetchone()[0]
    dirty = con.execute("SELECT COUNT(*) FROM proxies WHERE status='dirty'").fetchone()[0]
    by_anon = con.execute(
        "SELECT anon, COUNT(*) FROM proxies WHERE status='clean' GROUP BY anon"
    ).fetchall()
    by_scheme = con.execute(
        "SELECT scheme, COUNT(*) FROM proxies WHERE status='clean' GROUP BY scheme"
    ).fetchall()
    top = con.execute(
        "SELECT country, COUNT(*) c FROM proxies WHERE status='clean' "
        "GROUP BY country ORDER BY c DESC LIMIT 10"
    ).fetchall()
    con.close()
    print(f"total={total}  clean={clean}  dirty={dirty}")
    print("clean by anon:  ", dict(by_anon))
    print("clean by scheme:", dict(by_scheme))
    print("top countries:  ", [(r[0], r[1]) for r in top])

def serve(host="0.0.0.0", port=8099):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs

    class H(BaseHTTPRequestHandler):
        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if u.path == "/proxies":
                limit = int(qs.get("limit", ["100"])[0])
                min_score = int(qs["min_score"][0]) if "min_score" in qs else None
                country = qs.get("country", [None])[0]
                anon = qs.get("anon", [None])[0]
                rows = get_clean(limit=limit, min_score=min_score,
                                 country=country, anon=anon)
                self._json(200, {"count": len(rows), "proxies": rows})
            elif u.path == "/stats":
                con = db()
                total = con.execute("SELECT COUNT(*) FROM proxies").fetchone()[0]
                clean = con.execute("SELECT COUNT(*) FROM proxies WHERE status='clean'").fetchone()[0]
                con.close()
                self._json(200, {"total": total, "clean": clean})
            elif u.path == "/health":
                self._json(200, {"ok": True})
            else:
                self._json(404, {"error": "not found"})

        def log_message(self, fmt, *args):
            pass

    log.info(f"serving on http://{host}:{port}  (/proxies?limit=100&min_score=70&country=US&anon=elite)")
    HTTPServer((host, port), H).serve_forever()

# ---- main ----

def main():
    ap = argparse.ArgumentParser(description="Single-file proxy finder + validator")
    ap.add_argument("cmd", choices=["update", "serve", "export", "stats"])
    ap.add_argument("arg", nargs="?", help="export path / etc.")
    ap.add_argument("--workers", type=int, default=200)
    ap.add_argument("--port", type=int, default=8099)
    a = ap.parse_args()

    if a.cmd == "update":
        update(max_workers=a.workers)
    elif a.cmd == "serve":
        serve(port=a.port)
    elif a.cmd == "export":
        export(a.arg or "clean.txt",
               fmt="json" if (a.arg or "").endswith(".jsonl") else "plain")
    elif a.cmd == "stats":
        stats()

if __name__ == "__main__":
    main()
