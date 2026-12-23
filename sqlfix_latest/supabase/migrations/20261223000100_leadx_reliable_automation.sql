-- Reliable automation and reply routing. Additive and idempotent.

-- One automation-made deal per lead, even when two workers handle the same reply.
-- Existing duplicates (if any) are kept; the index is then skipped with a notice so the migration never blocks.
DO $$
BEGIN
  CREATE UNIQUE INDEX IF NOT EXISTS uq_deals_automation_assignment
    ON public.deals (tenant_id, source_assignment_id)
    WHERE source = 'leadx_automation' AND source_assignment_id IS NOT NULL;
EXCEPTION WHEN unique_violation THEN
  RAISE NOTICE 'uq_deals_automation_assignment skipped: duplicate automation deals exist';
END $$;

-- Worker recovery looks for events whose lock is old.
CREATE INDEX IF NOT EXISTS idx_automation_events_processing
  ON public.automation_events (locked_at) WHERE status = 'processing';

-- Replies that more than one client could own. Only the service role reads this table: it holds mail of several clients.
CREATE TABLE IF NOT EXISTS public.unmatched_replies (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  message_id text NOT NULL UNIQUE,
  from_email text NOT NULL,
  subject text,
  body_text text,
  raw_mime text NOT NULL,
  candidate_tenants uuid[] NOT NULL DEFAULT '{}',
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','assigned','dismissed')),
  assigned_tenant_id uuid REFERENCES public.tenants(id) ON DELETE SET NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  resolved_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_unmatched_replies_open ON public.unmatched_replies (created_at DESC) WHERE status = 'open';
ALTER TABLE public.unmatched_replies ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.unmatched_replies FROM anon, authenticated;
GRANT ALL ON public.unmatched_replies TO service_role;

NOTIFY pgrst, 'reload schema';
