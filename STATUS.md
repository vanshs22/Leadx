# Acelune (LeadX): where the project stands

Date: 26 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`.

## Proxy (always-on, good proxies only)

- Starts automatically when the process starts (no manual `proxyfinder.py` command).
- Immediately runs an update so only scored proxies are available.
- Refreshes in the background every 30 minutes (configurable).
- Default minimum score is **70**. Only clean, high-score proxies are used.
- The first discovery fetch waits for a short bounded pool load, so ready proxies are used instead of falling back to direct on an empty in-memory list.
- `proxyfinder` marks a proxy clean only after a verified HTTPS/TLS check. HTTP-only or TLS-broken proxies stay dirty. Datacenter ISPs (when geo lookup returns them) score lower than residential ones.
- `PROXY_POOL_FILE` and `LEADX_DIRECTORY_PROXY` accept authenticated residential URLs (`http://user:pass@host:port`, `socks5://user:pass@host:port`). Credentials are masked in logs.
- `RESIDENTIAL_PROXY_URL` / `LEADX_RESIDENTIAL_PROXY_URL` accept a rotating gateway with `{session}` templating. Residential/authenticated exits are preferred over the free public pool.
- Directory and enrichment fallback fetches use Chrome TLS/HTTP2 impersonation when `curl_cffi` is installed, then Scrapling, then httpx. `robots.txt` uses the same proxy and impersonated client.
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
