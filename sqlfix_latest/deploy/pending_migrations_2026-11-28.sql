-- LeadX: apply the 2 migrations missing from this database. Run once in the Supabase SQL editor (idempotent: IF NOT EXISTS).
-- Verified missing on 2026-11-28 by comparing supabase/migrations against the live PostgREST schema.
BEGIN;

-- Fetch-intelligence ledgers: one row per fetch attempt (provider-level) and one per lead acquisition outcome.
-- Written by the service role only (RLS on, no anon/authenticated policies); tenants read them through /crm/{tenant}/engine/fetching.

create table if not exists public.fetch_attempts (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid references public.tenants(id) on delete cascade,
  run_id text,
  lead_key text,
  discovery_source text,
  domain text not null,
  url text,
  provider text not null,
  trigger text,
  category text not null,
  kind text,
  http_status integer,
  ok boolean not null default false,
  elapsed_ms integer,
  bytes integer,
  cost numeric not null default 0 check (cost >= 0),
  error text,
  created_at timestamptz not null default now()
);
create index if not exists fetch_attempts_tenant_idx on public.fetch_attempts(tenant_id, created_at desc);
create index if not exists fetch_attempts_domain_idx on public.fetch_attempts(domain, created_at desc);

create table if not exists public.fetch_outcomes (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid references public.tenants(id) on delete cascade,
  run_id text,
  lead_key text,
  discovery_source text,
  domain text,
  website_fetched boolean not null default false,
  category text,
  challenge text,
  http_status integer,
  provider text,
  acquisition text not null check (acquisition in ('fetched','recovered','corroborated','hint_only','failed')),
  recovery_sources jsonb,
  completeness numeric,
  fields jsonb,
  elapsed_ms integer,
  cost numeric not null default 0 check (cost >= 0),
  tokens integer not null default 0 check (tokens >= 0),
  needs_human boolean not null default false,
  human_status text check (human_status in ('pending','resolved','dismissed','retry_requested')),
  created_at timestamptz not null default now()
);
create index if not exists fetch_outcomes_tenant_idx on public.fetch_outcomes(tenant_id, created_at desc);
create index if not exists fetch_outcomes_human_idx on public.fetch_outcomes(tenant_id, created_at desc) where needs_human and human_status = 'pending';

alter table public.fetch_attempts enable row level security;
alter table public.fetch_outcomes enable row level security;

-- Outreach guardrails: approval mode (auto_send off by default), EU/UK exclusion (on by default), lawful-basis note.
-- Additive and idempotent. Existing campaigns switch to approval mode, which is the safe default.
ALTER TABLE IF EXISTS public.autonomous_campaigns
  ADD COLUMN IF NOT EXISTS auto_send boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS exclude_eu_uk boolean NOT NULL DEFAULT true,
  ADD COLUMN IF NOT EXISTS lawful_basis_note text;

-- email_sends.provider_id also stores the SMTP Message-ID; IMAP reply matching looks it up.
CREATE INDEX IF NOT EXISTS idx_email_sends_provider_id ON public.email_sends (provider_id) WHERE provider_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_email_sends_to_email ON public.email_sends (to_email);

NOTIFY pgrst, 'reload schema';

NOTIFY pgrst, 'reload schema';
COMMIT;
