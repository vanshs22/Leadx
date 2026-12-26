# Proxy finder

`proxyfinder.py` finds, validates, and scores public proxies. LeadX can use the clean pool for directory, public SearXNG, and site/enrichment fetches when `PROXY_POOL_URL` or `PROXY_POOL_FILE` is set. With those empty, requests stay direct.

## Install

```
pip install requests
pip install 'requests[socks]'   # needed for SOCKS4/SOCKS5
```

HTTP proxies work with the app's existing `httpx`. SOCKS proxies also need `socksio` (`pip install socksio` or `httpx[socks]`). SOCKS entries are skipped when that package is missing.

## Commands

```
python3 tools/proxyfinder.py update              # scrape, validate, and score
python3 tools/proxyfinder.py serve               # HTTP API on :8099
python3 tools/proxyfinder.py export clean.txt    # write clean proxies
python3 tools/proxyfinder.py export clean.jsonl  # write clean proxies as JSON lines
python3 tools/proxyfinder.py stats               # pool breakdown
```

`--workers` sets the update pool size (default 200). `--port` sets the serve port (default 8099).

## Optional environment variables

| Name | Purpose |
|---|---|
| `PF_DB` | SQLite path for this tool. Default: `proxies.db` in the current directory. |
| `ABUSEIPDB_KEY` | AbuseIPDB reputation checks. Without it, those scores stay unused. |
| `IPQS_KEY` | IPQualityScore fraud checks for this tool. Contact verification uses `IPQS_API_KEY`. |
| `PROXY_POOL_URL` | LeadX setting. Example: `http://127.0.0.1:8099/proxies`. Empty keeps direct requests. |
| `PROXY_POOL_FILE` | LeadX setting. Path to `clean.txt` or `clean.jsonl` from `export`. |
| `PROXY_POOL_MIN_SCORE` | Lowest score kept from the pool. Default 60. |
| `PROXY_POOL_TTL` | Seconds between pool refreshes. Default 300. Refresh does not block scrapes. |
| `PROXY_POOL_COOLDOWN` | Seconds a proxy stays skipped after timeout, error, 403, or 429. Default 120. |

Without the paid keys, reputation falls back to free DNSBL lookups (Spamhaus, SpamCop, Barracuda).

## HTTP API

`serve` listens on port 8099:

- `GET /proxies?limit=100&min_score=70&country=United%20States&anon=elite`
- `GET /stats`
- `GET /health`

## Wiring

1. Run `python3 tools/proxyfinder.py update`, then `serve` or `export`.
2. Set `PROXY_POOL_URL=http://127.0.0.1:8099/proxies` or `PROXY_POOL_FILE` to the export path.
3. Leave `LEADX_DIRECTORY_PROXY` unset if you want rotation. A set `LEADX_DIRECTORY_PROXY` still uses that one paid proxy.

Internal hosts (including Docker `searxng`), Supabase, payments, and keyed search APIs stay direct. If the pool is empty or unreachable, LeadX falls back to a direct request.

## Caveats

- `serve` binds `0.0.0.0` and has no authentication. Anyone who can reach the port can read the clean pool. Bind it to localhost or a private network.
- `country` matches the full country name stored from the geo lookup, such as `United States`, not a code such as `US`.
- Pytest and `LOCAL_VALIDATION_MODE` keep the direct path.
