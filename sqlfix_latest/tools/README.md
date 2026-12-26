# proxyfinder

Single-file proxy finder, HTTPS validator, reputation filter, and local HTTP API.

```
python tools/proxyfinder.py update           # scrape + validate + score
python tools/proxyfinder.py serve            # HTTP API on :8099 returning clean proxies
python tools/proxyfinder.py serve --residential-only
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
- residential, ISP, or mobile exits classified from IP/ASN metadata (`ip_type`)
- datacenter IPs are capped at score 55 and never enter the `min_score=70` clean tier

HTTPS checks use strict certificate verification. A `CERTIFICATE_VERIFY_FAILED` / self-signed MITM proxy is rejected immediately. Alive proxies are flushed to SQLite in small batches so `serve` can return verified residential/ISP exits while a scan is still running.

`GET /proxies?ip_type=residential,isp,mobile` and `--residential-only` keep datacenter exits out of the served list.

Existing SQLite databases are migrated in place: `https_ok` and `ip_type` are added if missing.

Optional env: `PF_DB`, `PF_HTTPS_TEST_URL`, `ABUSEIPDB_KEY`, `IPQS_KEY`.

## Using the pool from LeadX

- `GEONIX_API_KEY` — read-only Geonix API key. LeadX loads `/resident/lists` and builds a rotating `{session}` gateway. Optional: `GEONIX_LIST_ID`, `GEONIX_COUNTRY` (default `US`), `GEONIX_GATEWAY_HOST` (default `us.res.geonix.com`), `GEONIX_GATEWAY_PORT` (default `10000`). A manual `RESIDENTIAL_PROXY_URL` overrides the auto-built gateway. Order endpoints are never called.
- `RESIDENTIAL_PROXY_URL` / `LEADX_RESIDENTIAL_PROXY_URL` — rotating residential gateway. `{session}` is replaced with a fresh id on every request or retry
- `ISP_PROXY_LIST_URL` — provider API or private ISP/residential list (plain text, `host:port:user:pass`, full URLs, or Webshare JSON)
- `ISP_PROXY_LIST_AUTH_HEADER` — optional auth header for that list URL
- `LEADX_DIRECTORY_PROXY` — one paid/residential egress URL for directory fetches
- `PROXY_POOL_FILE` — newline, JSON, or JSONL list; authenticated URLs such as `http://user:pass@host:port` and `socks5://user:pass@host:port` are accepted
- `PROXY_POOL_URL` — proxyfinder `/proxies` endpoint, requested with `min_score>=70` and non-datacenter `ip_type`
- `PROXY_POOL_MIN_SCORE` — default 70
- `PROXY_POOL_LOAD_TIMEOUT` — seconds for the first bounded pool load (default 3)
- `LEADX_STEALTH_BROWSER_FALLBACK` — default on; Scrapling `StealthyFetcher` after a Cloudflare JS challenge. Skipped in pytest/CI or when browser binaries are missing
- `LEADX_PROXY_BANDWIDTH_SAVER` — default `1`. Direct Chrome-TLS first for enrichment and non-Cloudflare directories. Set `0` to proxy every request.
- `LEADX_PROXY_FORCE_DOMAINS` — domains that use the residential proxy immediately (default `yellowpages.com,superpages.com,dexknows.com`)
- `LEADX_PROXY_MAX_BYTES` — proxied HTML cap (default 2_000_000)

Priority: rotating residential gateway first; then ISP list / directory proxy / pool file; then the residential/ISP-verified proxyfinder pool.

Gateway examples (placeholders only):

```
RESIDENTIAL_PROXY_URL=http://brd-customer-XXXX-zone-residential-session-{session}:PASSWORD@brd.superproxy.io:22225
RESIDENTIAL_PROXY_URL=http://user-session-{session}:PASSWORD@gate.decodo.com:7000
RESIDENTIAL_PROXY_URL=http://user-session-{session}:PASSWORD@geo.iproyal.com:12321
RESIDENTIAL_PROXY_URL=http://customer-USER-sessid-{session}:PASSWORD@pr.oxylabs.io:7777
GEONIX_API_KEY=YOUR_GEONIX_API_KEY
GEONIX_COUNTRY=US
RESIDENTIAL_PROXY_URL=http://USER_c_US_s_{session}:PASSWORD@us.res.geonix.com:10000
RESIDENTIAL_PROXY_URL=http://LOGIN:PASSWORD@gw.dataimpulse.com:823
PROXY_POOL_FILE=isp-proxies.txt
LEADX_PROXY_BANDWIDTH_SAVER=1
```

On a Geonix 3 GB plan, set `GEONIX_API_KEY` and keep `LEADX_PROXY_BANDWIDTH_SAVER=1`. LeadX only calls Geonix list, download, and package-info endpoints. Hotfrog and ordinary business websites are fetched directly with Chrome TLS. Paid residential bandwidth is used immediately for Yellow Pages, Superpages, and DexKnows, and only after a direct 403/429/503 or WAF block on other hosts. Proxied requests send `Accept-Encoding: gzip, deflate, br`, skip images/PDFs/videos, and stop reading HTML after `LEADX_PROXY_MAX_BYTES`. The API key and proxy passwords are masked in logs.

Directory and enrichment fallback fetches prefer Chrome TLS/HTTP2 impersonation via `curl_cffi`, then Scrapling, then httpx. `robots.txt` uses the same proxy and impersonated fetch. Credentials and session ids in userinfo are masked in logs and error messages.
