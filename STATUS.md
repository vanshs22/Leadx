# Acelune (LeadX): where the project stands

Date: 26 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`.

## Proxy (always-on, good proxies only)

- Starts automatically when the process starts (no manual `proxyfinder.py` command).
- Immediately runs an update so only scored proxies are available.
- Refreshes in the background every 30 minutes (configurable).
- Default minimum score is **70**. Only clean, high-score proxies are used.
- The first discovery fetch waits for a short bounded pool load, so ready proxies are used instead of falling back to direct on an empty in-memory list.
- `proxyfinder` marks a proxy clean only after a verified HTTPS/TLS check. Self-signed or MITM exits are rejected. Datacenter IPs are classified and capped at score 55, so `min_score=70` returns residential/ISP/mobile exits only. Alive proxies are written to SQLite during the scan.
- `PROXY_POOL_FILE` and `LEADX_DIRECTORY_PROXY` accept authenticated residential URLs (`http://user:pass@host:port`, `socks5://user:pass@host:port`). Credentials are masked in logs.
- `RESIDENTIAL_PROXY_URL` / `LEADX_RESIDENTIAL_PROXY_URL` accept a rotating gateway with `{session}` templating. Residential/authenticated exits are preferred over the free public pool.
- `GEONIX_API_KEY` loads Geonix residential lists over the read-only API and builds `http://USER_c_US_s_{session}:PASSWORD@us.res.geonix.com:10000` unless a manual residential URL is set. Package traffic is available for low-bandwidth warnings. Order endpoints are never called. The API key is masked in logs.
- `ISP_PROXY_LIST_URL` (optional `ISP_PROXY_LIST_AUTH_HEADER`) loads static ISP/residential lists from a provider API. Priority: rotating gateway, then ISP list / directory proxy / pool file, then the verified proxyfinder pool.
- Directory and enrichment fallback fetches use Chrome TLS/HTTP2 impersonation when `curl_cffi` is installed, then Scrapling, then httpx. A Cloudflare JS challenge can escalate to Scrapling `StealthyFetcher` unless pytest/CI or `LEADX_STEALTH_BROWSER_FALLBACK=0`. `robots.txt` uses the same proxy and impersonated client.
- `LEADX_PROXY_BANDWIDTH_SAVER=1` (default) fetches non-Cloudflare sites directly and spends residential bandwidth on Yellow Pages / Superpages / DexKnows, or after a direct 403/429/503. Proxied fetches request compressed HTML, skip binary assets, and cap response size. Set `LEADX_PROXY_BANDWIDTH_SAVER=0` to proxy every request.
- Discovery (`discover_directories`) waits up to 20 seconds for good proxies before the first fetch.
- Tries up to 3 proxies per page. Bad ones are cooled down.
- If the pool is empty or down, the request goes **direct**. No breakage.
- Paid/API hosts and internal addresses are never proxied.

## How it behaves on deploy

1. Process starts → `proxy_autostart` launches serve + update.
2. Discovery or enrichment starts → `ensure_ready` checks for score >= 70 proxies.
3. Fetches use those proxies. Failed proxies are skipped.
4. Direct fallback if none are ready.

## Other features (unchanged, additive)

- Tier-gated paid fallback (Managed/Agency only, free first).
- Deliverability helpers, research agent, sample leads, cost transparency, waterfall planner, vertical packs, CRM polish.

## Left to do (needs you)

- Stripe prices, optional Serper/Hunter/Apollo keys (highest tier only), Socrata token, deploy, legal.
- Wire sample leads and deliverability into live routes when ready.
