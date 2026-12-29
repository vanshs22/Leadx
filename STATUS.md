# Acelune (LeadX): where the project stands

Date: 26 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`.

## Proxy

Only proxies you pay for or run yourself. The free public proxy finder was removed.

- `PROXY_POOL_FILE` and `LEADX_DIRECTORY_PROXY` accept authenticated residential URLs (`http://user:pass@host:port`, `socks5://user:pass@host:port`). Credentials are masked in logs.
- `RESIDENTIAL_PROXY_URL` / `LEADX_RESIDENTIAL_PROXY_URL` accept a rotating gateway with `{session}` templating. 
- `GEONIX_API_KEY` loads Geonix residential lists over the read-only API and builds `http://USER_c_US_s_{session}:PASSWORD@us.res.geonix.com:10000` unless a manual residential URL is set. Package traffic is available for low-bandwidth warnings. Order endpoints are never called. The API key is masked in logs.
- `ISP_PROXY_LIST_URL` (optional `ISP_PROXY_LIST_AUTH_HEADER`) loads static ISP/residential lists from a provider API. Priority: rotating gateway, then ISP list / directory proxy / list file.
- Directory and enrichment fallback fetches use Chrome TLS/HTTP2 impersonation when `curl_cffi` is installed, then Scrapling, then httpx. A Cloudflare JS challenge can escalate to Scrapling `StealthyFetcher` unless pytest/CI or `LEADX_STEALTH_BROWSER_FALLBACK=0`. `robots.txt` uses the same proxy and impersonated client.
- `LEADX_PROXY_BANDWIDTH_SAVER=1` (default) fetches non-Cloudflare sites directly and spends residential bandwidth on Yellow Pages / Superpages / DexKnows, or after a direct 403/429/503. Proxied fetches request compressed HTML, skip binary assets, and cap response size. Set `LEADX_PROXY_BANDWIDTH_SAVER=0` to proxy every request.
- Tries up to 3 proxies per page. Bad ones are cooled down.
- With no proxy set, or an empty list, the request goes **direct**.
- Paid/API hosts and internal addresses are never proxied.

## Other features (unchanged, additive)

- Tier-gated paid fallback (Managed/Agency only, free first).
- Deliverability helpers, research agent, sample leads, cost transparency, waterfall planner, vertical packs, CRM polish.

## Left to do (needs you)

- Stripe prices, optional Serper/Hunter/Apollo keys (highest tier only), Socrata token, deploy, legal.
- Wire sample leads and deliverability into live routes when ready.
