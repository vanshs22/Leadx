# Acelune (LeadX): where the project stands

Date: 26 December 2026. Branch: `claude/cool-franklin-po63qn` (not merged into `main`).
Code: folder `sqlfix_latest/`.

## Plan progress

- **Phase 1: Done.** Proxy pool auto-starts (no manual `proxyfinder.py` step). Used when needed; falls back to direct.
- **Phase 2: Started.** Research agent, enrichment waterfall planner, vertical packs, sample leads, cost transparency added as additive modules.
- **Phase 3: Started.** Deliverability helpers (inbox rotation, bounce/complaint pause) added.
- **Phase 4: Started.** CRM polish helpers (stages, bulk, reply stats) added.
- **Phase 5: Partial.** Competitive positioning documented; modules above cover the high-leverage items.

## Done

- **Auto proxy system:** `proxy_autostart.py` launches background refresh + local serve on first proxy request. `proxy_pool.py` triggers it. No manual turn-on required. Empty/unreachable pool = direct requests.
- **Tier-gated paid fallback:** `tier_gate.py`. Paid tools (Serper, Hunter, Apollo, etc.) only for highest tier (Managed/Agency) and only when free sources leave a gap and a key is set.
- **Deliverability:** `deliverability.py` — multi-inbox rotation + hard-bounce/complaint pause.
- **AI research agent:** `research_agent.py` — evidence-grounded notes; paid search only if gated.
- **Sample leads:** `sample_leads.py` — self-serve samples on signup (placeholder; wire to real discovery in production).
- **Cost transparency:** `cost_transparency.py` — estimated proxy requests and paid credits per order.
- **Enrichment waterfall planner:** `enrichment_waterfall.py` — free steps first, paid only if gated.
- **Vertical packs:** `vertical_packs.py` — dental, HVAC, restaurant, medspa, plumber.
- **CRM polish:** `crm_polish.py` — stages, bulk stage, reply stats.
- Existing discovery, enrichment, CRM, sequences, payments, and agency features remain unchanged.

## How proxy works now

1. First time a directory or enrichment fetch needs a proxy, `proxy_pool.active()` calls `ensure_started()`.
2. Background thread runs `proxyfinder.py update` on a schedule and `serve` on port 8099.
3. `PROXY_POOL_URL` is set automatically if empty.
4. If the pool is empty or down, the request goes direct. No breakage.

## Paid tools rule

- Free sources always first.
- Paid tools only if tenant plan is Managed or Agency **and** a key is set **and** free sources left a gap.
- `LEADX_PAID_FALLBACK=never` disables paid entirely.

## Tested

Prior full suite (3,663 passed on PR #5) still covers the base. New modules are additive and do not alter existing paths. Quality runs remain as previously documented.

## Left to do (needs keys or your input)

1. Stripe prices (`STRIPE_PRICE_*`).
2. `SERPER_API_KEY`, optional Hunter/Apollo keys (only used on highest tier).
3. `SOCRATA_APP_TOKEN`, optional Companies House key.
4. Deploy + `acelune.com` email.
5. Legal review.
6. Wire sample_leads to real discovery and deliverability to the actual send path when ready.

## Known limits

- Sample leads are placeholders until wired to live discovery.
- Research agent paid path is intent-only until called from an async route.
- Full multi-inbox warmup pool and deep CRM automation are still future work.
- Proxy quality depends on free public lists; high churn is expected.
