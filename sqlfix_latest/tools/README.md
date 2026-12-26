# proxyfinder

Single-file proxy finder, HTTPS validator, reputation filter, and local HTTP API.

```
python tools/proxyfinder.py update           # scrape + validate + score
python tools/proxyfinder.py serve            # HTTP API on :8099 returning clean proxies
python tools/proxyfinder.py export clean.txt
python tools/proxyfinder.py stats
```

## Validation

A proxy is alive only after a plain HTTP check. It is treated as **clean** only when it also completes a real HTTPS request with certificate verification enabled (`https://httpbin.org/ip`, with `https://api.ipify.org` as a fallback). Proxies that cannot tunnel TLS are stored as dirty (`https_ok=0`) and are never served as clean.

Scoring prefers:

- verified HTTPS
- elite anonymity and no IP leak
- low latency
- clean DNSBL / AbuseIPDB / IPQS reputation when those checks are available
- residential or non-datacenter ISPs when geo lookup returns `isp` (DigitalOcean and other cloud hosts are scored down)

Existing SQLite databases are migrated in place: `https_ok` is added if the column is missing. CLI commands are unchanged.

Optional env: `PF_DB`, `PF_HTTPS_TEST_URL`, `ABUSEIPDB_KEY`, `IPQS_KEY`.

## Using the pool from LeadX

- `PROXY_POOL_URL` — proxyfinder `/proxies` endpoint
- `PROXY_POOL_FILE` — newline, JSON, or JSONL list; authenticated URLs such as `http://user:pass@host:port` and `socks5://user:pass@host:port` are accepted
- `RESIDENTIAL_PROXY_URL` / `LEADX_RESIDENTIAL_PROXY_URL` — rotating residential gateway. `{session}` is replaced with a fresh id on every request or retry
- `LEADX_DIRECTORY_PROXY` — one paid/residential egress URL for directory fetches
- `PROXY_POOL_MIN_SCORE` — default 70
- `PROXY_POOL_LOAD_TIMEOUT` — seconds for the first bounded pool load (default 3)

Priority: residential gateway / `LEADX_DIRECTORY_PROXY` / `PROXY_POOL_FILE` first; free `PROXY_POOL_URL` only when none of those are set.

Gateway examples (placeholders only):

```
RESIDENTIAL_PROXY_URL=http://brd-customer-XXXX-zone-residential-session-{session}:PASSWORD@brd.superproxy.io:22225
RESIDENTIAL_PROXY_URL=http://user-session-{session}:PASSWORD@gate.decodo.com:7000
RESIDENTIAL_PROXY_URL=http://user-session-{session}:PASSWORD@geo.iproyal.com:12321
RESIDENTIAL_PROXY_URL=http://customer-USER-sessid-{session}:PASSWORD@pr.oxylabs.io:7777
PROXY_POOL_FILE=isp-proxies.txt
```

Directory and enrichment fallback fetches prefer Chrome TLS/HTTP2 impersonation via `curl_cffi`, then Scrapling, then httpx. `robots.txt` uses the same proxy and impersonated fetch. Credentials and session ids in userinfo are masked in logs and error messages.
