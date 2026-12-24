-- Automatic leads for customers, fair sharing of leads between customers, and new leads assigned to teammates in turn. Additive.

-- 'verified' starts a discovery request, 'list' starts a bulk order. Existing schedules keep doing what they did.
ALTER TABLE public.campaign_schedules ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'verified';
ALTER TABLE public.campaign_schedules DROP CONSTRAINT IF EXISTS campaign_schedules_kind_check;
ALTER TABLE public.campaign_schedules ADD CONSTRAINT campaign_schedules_kind_check CHECK (kind IN ('verified', 'list'));
CREATE INDEX IF NOT EXISTS idx_campaign_schedules_due ON public.campaign_schedules (next_run_at) WHERE active;
CREATE INDEX IF NOT EXISTS idx_campaign_schedules_tenant ON public.campaign_schedules (tenant_id, created_at DESC);

-- One business goes to at most 5 customers. A limit that was already set stays.
INSERT INTO public.leadx_limits (id, max_customers_per_lead) VALUES (true, 5)
ON CONFLICT (id) DO UPDATE SET max_customers_per_lead = COALESCE(leadx_limits.max_customers_per_lead, 5);

CREATE OR REPLACE FUNCTION public.leadx_lead_is_full(p_lead_id uuid, p_tenant_id uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT COALESCE((SELECT count(DISTINCT tenant_id) FROM lead_assignments
                    WHERE lead_id = p_lead_id AND tenant_id <> p_tenant_id AND status NOT IN ('rejected', 'expired'))
                  >= (SELECT max_customers_per_lead FROM leadx_limits), false)
$$;

-- Waiting businesses of an order in a new order: those that fewer customers have come first, then the most reachable.
CREATE OR REPLACE FUNCTION public.leadx_rank_order(p_order_id uuid)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE v_count integer; v_first integer; v_ids text[]; v_nestloop text := current_setting('enable_nestloop');
BEGIN
  -- One index look-up per business, then one update by list. Written as joins, a 50,000 lead order took minutes: the rows are new, so the planner has no counts for them.
  SELECT min(x.seq), array_agg(x.source_id ORDER BY x.sold, x.seq, x.source_id) INTO v_first, v_ids FROM (
    SELECT i.source_id, i.seq,
           (SELECT count(DISTINCT a.tenant_id) FROM lead_assignments a
             WHERE a.status NOT IN ('rejected', 'expired')
               AND a.lead_id = ANY (ARRAY(SELECT g.id FROM leads_global g WHERE g.fingerprint = i.lead->>'fingerprint')
                                 || ARRAY(SELECT g.id FROM leads_global g WHERE g.phone_normalized = i.lead->>'phone_normalized'))) AS sold
      FROM bulk_order_items i WHERE i.order_id = p_order_id AND i.state = 'waiting') x;
  PERFORM set_config('enable_nestloop', 'off', true);
  UPDATE bulk_order_items b SET seq = v_first + r.place::int - 1
    FROM unnest(v_ids) WITH ORDINALITY AS r(source_id, place)
   WHERE b.order_id = p_order_id AND b.source_id = r.source_id AND b.seq <> v_first + r.place::int - 1;
  GET DIAGNOSTICS v_count = ROW_COUNT;
  PERFORM set_config('enable_nestloop', v_nestloop, true);
  RETURN v_count;
END $$;

-- New leads go to teammates in turn when the workspace turned that on. Statement level, so every way of delivery follows it.
ALTER TABLE public.tenants
  ADD COLUMN IF NOT EXISTS assign_in_turn boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS assign_turn integer NOT NULL DEFAULT 0;

CREATE OR REPLACE FUNCTION public.leadx_assign_in_turn()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  t record;
  v_people text[];
  v_turn integer;
BEGIN
  FOR t IN SELECT n.tenant_id, count(*)::int AS amount FROM new_rows n JOIN tenants x ON x.id = n.tenant_id AND x.assign_in_turn
            WHERE COALESCE(n.assigned_to, '') = '' GROUP BY n.tenant_id ORDER BY n.tenant_id LOOP
    SELECT array_agg(DISTINCT lower(email)) INTO v_people FROM tenant_members
     WHERE tenant_id = t.tenant_id AND status = 'active' AND role <> 'viewer' AND COALESCE(email, '') <> '';
    CONTINUE WHEN v_people IS NULL;
    UPDATE tenants SET assign_turn = (assign_turn + t.amount) % 1000000 WHERE id = t.tenant_id RETURNING assign_turn INTO v_turn;
    v_turn := v_turn - t.amount + 1000000;
    WITH r AS (SELECT id, (row_number() OVER (ORDER BY tier NULLS LAST, id) - 1)::int AS k FROM new_rows
                WHERE tenant_id = t.tenant_id AND COALESCE(assigned_to, '') = '')
    UPDATE lead_assignments a SET assigned_to = v_people[1 + (v_turn + r.k) % array_length(v_people, 1)] FROM r WHERE a.id = r.id;
  END LOOP;
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS trg_assign_in_turn ON public.lead_assignments;
CREATE TRIGGER trg_assign_in_turn AFTER INSERT ON public.lead_assignments
  REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION public.leadx_assign_in_turn();

REVOKE ALL ON FUNCTION public.leadx_lead_is_full(uuid, uuid), public.leadx_rank_order(uuid), public.leadx_assign_in_turn() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_lead_is_full(uuid, uuid), public.leadx_rank_order(uuid) TO service_role;

NOTIFY pgrst, 'reload schema';
