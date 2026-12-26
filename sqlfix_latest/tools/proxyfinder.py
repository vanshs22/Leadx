#!/usr/bin/env python3
# language: Python 3.11
# deps: pip install requests
# single-file proxy finder + HTTPS/TLS validator + reputation filter + server.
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
HTTPS_TEST_URLS = (
    os.getenv("PF_HTTPS_TEST_URL", "https://httpbin.org/ip"),
    "https://api.ipify.org?format=json",
)
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ProxyFinder/1.0)"}
DATACENTER_MARKERS = (
    "digitalocean", "digital ocean", "amazon", "aws", "google cloud", "google llc",
    "microsoft", "azure", "linode", "akamai", "ovh", "hetzner", "vultr", "contabo",
    "choopa", "leaseweb", "oracle cloud", "alibaba", "tencent", "cloudflare",
    "datacamp", "m247", "psychz", "colocrossing", "quadranet", "hostinger", "ionos",
    "linode", "vultr", "choopa", "hurricane electric", "cogent", "leaseweb",
    "ovhcloud", "scaleway", "upcloud", "kamatera", "rackspace", "softlayer",
    "ibm cloud", "oracle", "huawei cloud", "zenlayer", "datacamp", "cdn77",
    "colocrossing", "quadranet", "psychz", "sharktech", "frantech", "buyvm",
)
RESIDENTIAL_MARKERS = (
    "comcast", "verizon", "at&t", "att ", "charter", "spectrum", "cox ",
    "optimum", "frontier", "centurylink", "lumen", "t-mobile", "tmobile",
    "vodafone", "telefonica", "orange", "bt ", "virgin media", "sky broadband",
    "rogers", "bell canada", "telstra", "optus", "jio", "airtel", "bsnl",
    "deutsche telekom", "telecom italia", "proximus", "kpn", "ziggo",
)
ISP_MARKERS = (
    "broadband", "fiber", "fibre", "cable", "telecom", "communications",
    "isp", "internet service", "wireless", "mobile",
)
FLUSH_EVERY = 25

ABUSE_KEY = os.getenv("ABUSEIPDB_KEY", "")
IPQS_KEY  = os.getenv("IPQS_KEY", "")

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

def init_db():
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS proxies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        addr TEXT UNIQUE,
        scheme TEXT,
        host TEXT,
        port INTEGER,
        latency_ms INTEGER,
        anon TEXT,
        leaks_ip INTEGER,
        country TEXT,
        isp TEXT,
        abuse_score INTEGER,
        ipqs_fraud INTEGER,
        dnsbl INTEGER,
        score INTEGER,
        status TEXT DEFAULT 'unknown',
        last_checked INTEGER,
        https_ok INTEGER,
        ip_type TEXT
    )""")
    cols = {row[1] for row in con.execute("PRAGMA table_info(proxies)")}
    if "https_ok" not in cols:
        con.execute("ALTER TABLE proxies ADD COLUMN https_ok INTEGER")
    if "ip_type" not in cols:
        con.execute("ALTER TABLE proxies ADD COLUMN ip_type TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_status ON proxies(status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_score ON proxies(score)")
    con.commit(); con.close()

def db():
    init_db()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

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
                m = re.match(r"^(?:(socks5|socks4|http)://)?([\d.]+):(\d+)$", line)
                if not m:
                    continue
                scheme = m.group(1) or ("socks4" if "socks4" in url else "socks5" if "socks5" in url else "http")
                addr = f"{scheme}://{m.group(2)}:{m.group(3)}"
                found.add(addr)
        except Exception as e:
            log.debug(f"scrape {url}: {e}")
    log.info(f"scraped {len(found)} unique proxy candidates")
    return found

def _proxies_dict(scheme, host, port):
    url = f"{scheme}://{host}:{port}"
    return {"http": url, "https": url}

def _exit_ip_from_payload(data):
    if not isinstance(data, dict):
        return ""
    origin = data.get("origin") or data.get("ip") or ""
    return str(origin).split(",")[0].strip()


def _tls_verify_failed(exc):
    text = str(exc).lower()
    return (
        isinstance(exc, requests.exceptions.SSLError)
        or "certificate_verify_failed" in text
        or "certificate verify failed" in text
        or "sslcertverificationerror" in text
    )


def check_https(proxies):
    """Return 1 if the proxy can complete a verified HTTPS/TLS request.

    Self-signed or MITM exits that fail certificate verification are rejected
    immediately and never treated as HTTPS-capable.
    """
    for url in HTTPS_TEST_URLS:
        if not url:
            continue
        try:
            r = requests.get(url, proxies=proxies, timeout=TIMEOUT, headers=HEADERS, verify=True)
            if r.status_code == 200:
                return 1
        except Exception as exc:
            if _tls_verify_failed(exc):
                return 0
            continue
    return 0


def validate(addr):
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
        exit_ip = _exit_ip_from_payload(data)
    except Exception:
        return None
    https_ok = check_https(proxies)
    anon = "elite"
    leaks = 0
    try:
        r2 = requests.get("http://httpbin.org/headers", proxies=proxies, timeout=TIMEOUT, headers=HEADERS)
        if r2.status_code == 200:
            hdrs = r2.json().get("headers", {})
            xff = hdrs.get("X-Forwarded-For")
            via = hdrs.get("Via")
            fwd = hdrs.get("Forwarded")
            if xff or via or fwd:
                anon = "anonymous"
                try:
                    real = requests.get(TEST_URL, timeout=5).json().get("origin", "").split(",")[0].strip()
                    if real and real in (xff or ""):
                        anon = "transparent"; leaks = 1
                except Exception:
                    pass
    except Exception:
        anon = "unknown"
    return {"addr": addr, "scheme": scheme, "host": host, "port": port,
            "latency": latency, "anon": anon, "leaks": leaks, "exit_ip": exit_ip,
            "https_ok": https_ok}

DNSBL_ZONES = ["zen.spamhaus.org", "bl.spamcop.net", "b.barracudacentral.org"]

def check_dnsbl(ip):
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
    empty = {"country": "", "isp": "", "org": "", "as": "", "mobile": False, "hosting": False}
    try:
        r = requests.get(
            f"http://ip-api.com/json/{ip}?fields=country,isp,org,as,mobile,hosting",
            timeout=5,
        )
        if r.status_code == 200:
            j = r.json() or {}
            return {
                "country": j.get("country", "") or "",
                "isp": j.get("isp", "") or "",
                "org": j.get("org", "") or "",
                "as": j.get("as", "") or "",
                "mobile": bool(j.get("mobile")),
                "hosting": bool(j.get("hosting")),
            }
    except Exception:
        pass
    return empty

def is_datacenter_isp(isp):
    text = (isp or "").lower()
    return bool(text) and any(marker in text for marker in DATACENTER_MARKERS)


def classify_ip_type(meta=None, isp=""):
    meta = meta or {}
    blob = " ".join(str(meta.get(k) or "") for k in ("isp", "org", "as")).lower()
    if isp:
        blob = f"{blob} {isp}".lower()
    if meta.get("mobile"):
        return "mobile"
    if meta.get("hosting") or is_datacenter_isp(blob):
        return "datacenter"
    if any(marker in blob for marker in RESIDENTIAL_MARKERS):
        return "residential"
    if any(marker in blob for marker in ISP_MARKERS):
        return "isp"
    if blob.strip():
        return "isp"
    return "unknown"


def score(latency, anon, leaks, abuse, ipqs, dnsbl, https_ok=1, isp="", ip_type=""):
    s = 100
    if latency > 5000: s -= 40
    elif latency > 2000: s -= 25
    elif latency > 1000: s -= 10
    elif latency > 500:  s -= 3
    if anon == "transparent": s -= 40
    elif anon == "anonymous":  s -= 15
    elif anon == "unknown":    s -= 10
    if leaks: s -= 30
    if abuse >= 0:  s -= min(abuse, 60)
    if ipqs >= 0:   s -= int(ipqs * 0.4)
    if dnsbl:       s -= 50
    if not https_ok: s -= 50
    kind = ip_type or classify_ip_type(isp=isp)
    if kind == "datacenter" or is_datacenter_isp(isp):
        s -= 25
        s = min(s, 55)
    return max(0, min(100, s))


def is_clean(score_value, https_ok, ip_type=""):
    if ip_type == "datacenter":
        return False
    return bool(https_ok) and score_value >= clean_threshold()

def clean_threshold():
    return 60

def _store_alive(con, r, now):
    dnsbl = check_dnsbl(r["exit_ip"])
    abuse = check_abuseipdb(r["exit_ip"])
    ipqs  = check_ipqs(r["exit_ip"])
    meta = geolookup(r["exit_ip"])
    country, isp = meta.get("country", ""), meta.get("isp", "")
    ip_type = classify_ip_type(meta, isp=isp)
    https_ok = int(r.get("https_ok") or 0)
    sc = score(r["latency"], r["anon"], r["leaks"], abuse, ipqs, dnsbl, https_ok=https_ok, isp=isp, ip_type=ip_type)
    status = "clean" if is_clean(sc, https_ok, ip_type=ip_type) else "dirty"
    con.execute("""INSERT INTO proxies
        (addr, scheme, host, port, latency_ms, anon, leaks_ip, country, isp,
         abuse_score, ipqs_fraud, dnsbl, score, status, last_checked, https_ok, ip_type)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(addr) DO UPDATE SET
          latency_ms=excluded.latency_ms, anon=excluded.anon,
          leaks_ip=excluded.leaks_ip, country=excluded.country, isp=excluded.isp,
          abuse_score=excluded.abuse_score, ipqs_fraud=excluded.ipqs_fraud,
          dnsbl=excluded.dnsbl, score=excluded.score, status=excluded.status,
          last_checked=excluded.last_checked, https_ok=excluded.https_ok,
          ip_type=excluded.ip_type
    """, (r["addr"], r["scheme"], r["host"], r["port"], r["latency"],
          r["anon"], r["leaks"], country, isp, abuse, ipqs, dnsbl,
          sc, status, now, https_ok, ip_type))
    return status == "clean"


def update(max_workers=200):
    init_db()
    addrs = scrape()
    if not addrs:
        log.warning("no candidates scraped")
        return
    log.info(f"validating {len(addrs)} proxies with {max_workers} workers…")
    con = db()
    now = int(time.time())
    alive = 0
    clean = 0
    pending = 0
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(validate, a): a for a in addrs}
        for i, f in enumerate(as_completed(futs), 1):
            try:
                r = f.result()
            except Exception:
                r = None
            if r:
                alive += 1
                if _store_alive(con, r, now):
                    clean += 1
                pending += 1
                if pending >= FLUSH_EVERY:
                    con.commit()
                    pending = 0
                    log.info(f"flushed {alive} alive proxies ({clean} clean)")
            if i % 200 == 0:
                log.info(f"  {i}/{len(addrs)} tested, {alive} alive")
    if pending:
        con.commit()
    con.close()
    log.info(f"stored. alive={alive} clean={clean} dirty={alive-clean}")

def get_clean(limit=100, min_score=None, country=None, anon=None, ip_type=None, residential_only=False):
    con = db()
    q = "SELECT addr, scheme, country, isp, latency_ms, anon, score, https_ok, ip_type FROM proxies WHERE status='clean' AND (https_ok IS NULL OR https_ok = 1)"
    params = []
    q += " AND (ip_type IS NULL OR ip_type != 'datacenter')"
    if min_score:
        q += " AND score >= ?"; params.append(min_score)
    if country:
        q += " AND country = ?"; params.append(country.upper())
    if anon:
        q += " AND anon = ?"; params.append(anon)
    wanted = []
    if residential_only:
        wanted = ["residential", "isp", "mobile"]
    elif ip_type:
        wanted = [p.strip().lower() for p in str(ip_type).split(",") if p.strip()]
    if wanted:
        q += " AND (ip_type IS NULL OR ip_type IN (%s))" % ",".join("?" * len(wanted))
        params.extend(wanted)
    q += " ORDER BY score DESC LIMIT ?"; params.append(limit)
    rows = con.execute(q, params).fetchall()
    con.close()
    return [dict(r) for r in rows]

def export(path, fmt="plain", residential_only=False):
    rows = get_clean(limit=100000, residential_only=residential_only)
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
    by_anon = con.execute("SELECT anon, COUNT(*) FROM proxies WHERE status='clean' GROUP BY anon").fetchall()
    by_scheme = con.execute("SELECT scheme, COUNT(*) FROM proxies WHERE status='clean' GROUP BY scheme").fetchall()
    https_ok = con.execute("SELECT COUNT(*) FROM proxies WHERE status='clean' AND https_ok = 1").fetchone()[0]
    by_type = con.execute("SELECT COALESCE(ip_type,'unknown'), COUNT(*) FROM proxies WHERE status='clean' GROUP BY ip_type").fetchall()
    top = con.execute("SELECT country, COUNT(*) c FROM proxies WHERE status='clean' GROUP BY country ORDER BY c DESC LIMIT 10").fetchall()
    con.close()
    print(f"total={total}  clean={clean}  dirty={dirty}  https_ok={https_ok}")
    print("clean by anon:  ", dict(by_anon))
    print("clean by scheme:", dict(by_scheme))
    print("clean by ip_type:", dict(by_type))
    print("top countries:  ", [(r[0], r[1]) for r in top])

def serve(host="0.0.0.0", port=8099, residential_only=False):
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
                ip_type = qs.get("ip_type", [None])[0]
                only = residential_only or qs.get("residential_only", ["0"])[0] in ("1", "true", "yes")
                rows = get_clean(limit=limit, min_score=min_score, country=country, anon=anon,
                                 ip_type=ip_type, residential_only=only)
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
    log.info(f"serving on http://{host}:{port}")
    HTTPServer((host, port), H).serve_forever()

def main():
    ap = argparse.ArgumentParser(description="Single-file proxy finder + validator")
    ap.add_argument("cmd", choices=["update", "serve", "export", "stats"])
    ap.add_argument("arg", nargs="?", help="export path / etc.")
    ap.add_argument("--workers", type=int, default=200)
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--residential-only", action="store_true",
                    help="serve/export only residential, ISP, and mobile exits")
    a = ap.parse_args()
    if a.cmd == "update":
        update(max_workers=a.workers)
    elif a.cmd == "serve":
        serve(port=a.port, residential_only=a.residential_only)
    elif a.cmd == "export":
        export(a.arg or "clean.txt", fmt="json" if (a.arg or "").endswith(".jsonl") else "plain",
               residential_only=a.residential_only)
    elif a.cmd == "stats":
        stats()

if __name__ == "__main__":
    main()
