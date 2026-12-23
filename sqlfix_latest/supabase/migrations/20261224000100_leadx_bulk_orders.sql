-- Bulk orders: 500 to 50,000 leads in one request. Additive and idempotent.
-- Every business found is one row in bulk_order_items and always has exactly one state.

CREATE TABLE IF NOT EXISTS public.bulk_orders (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
  created_by text,
  idempotency_key text NOT NULL,
  vertical text NOT NULL,
  country text NOT NULL CHECK (country ~ '^[A-Z]{2}$'),
  region text,
  city text,
  require_contact text NOT NULL DEFAULT 'any' CHECK (require_contact IN ('any','phone','email','website')),
  requested integer NOT NULL CHECK (requested BETWEEN 1 AND 50000),
  status text NOT NULL DEFAULT 'finding' CHECK (status IN ('finding','delivering','quota','completed','stopped','failed')),
  scanned integer NOT NULL DEFAULT 0,          -- businesses read from the source in finished passes
  source_done boolean NOT NULL DEFAULT false,  -- the source has no further matches
  delivered integer NOT NULL DEFAULT 0,
  fill_in boolean NOT NULL DEFAULT true,       -- read the websites of delivered leads afterwards
  fill_at timestamptz,                         -- last time a group of websites was read
  fill_done boolean NOT NULL DEFAULT false,
  error text,
  list_ready_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_bulk_orders_tenant ON public.bulk_orders (tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.bulk_order_items (
  order_id uuid NOT NULL REFERENCES public.bulk_orders(id) ON DELETE CASCADE,
  source_id text NOT NULL,
  seq integer NOT NULL,
  lane smallint GENERATED ALWAYS AS (seq % 8) STORED,  -- lets several website-reading jobs share one order without overlap
  lead jsonb NOT NULL,
  state text NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting','delivered','rejected','already_yours')),
  reason text,
  lead_id uuid,
  assignment_id uuid,
  filled_at timestamptz,
  PRIMARY KEY (order_id, source_id)
);
CREATE INDEX IF NOT EXISTS idx_bulk_items_state ON public.bulk_order_items (order_id, state, seq);
CREATE INDEX IF NOT EXISTS idx_bulk_items_fill ON public.bulk_order_items (order_id, seq) WHERE state = 'delivered' AND filled_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_bulk_items_domain ON public.bulk_order_items (order_id, (lead->>'website_domain')) WHERE state = 'delivered';

CREATE INDEX IF NOT EXISTS idx_bulk_orders_open ON public.bulk_orders (updated_at) WHERE status IN ('finding', 'delivering') OR (fill_in AND NOT fill_done);
CREATE INDEX IF NOT EXISTS idx_lead_assignments_tenant_id_id ON public.lead_assignments (tenant_id, id);

ALTER TABLE public.bulk_orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.bulk_order_items ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.bulk_orders, public.bulk_order_items FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.bulk_orders, public.bulk_order_items TO service_role;

-- Set-based checks need these; opt-outs may be stored in mixed case.
CREATE INDEX IF NOT EXISTS idx_optout_email_lower ON public.global_opt_out (lower(email)) WHERE email IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_supp_tenant_email_lower ON public.suppression_list (tenant_id, lower(email)) WHERE email IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_companies_tenant_phone ON public.companies (tenant_id, phone) WHERE phone IS NOT NULL;

-- One live-update message per batch instead of one per row (50,000 leads would send 150,000).
-- Same function as before with the first IF added.
CREATE OR REPLACE FUNCTION public.leadx_capture_event() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  row_data jsonb;
  tid uuid;
  rid text;
BEGIN
  IF current_setting('leadx.bulk', true) = 'on' THEN
    RETURN NULL;  -- AFTER trigger: the result is ignored
  END IF;
  -- DELETE must read OLD so the event remains on the deleted row's tenant topic.
  row_data := CASE WHEN TG_OP = 'DELETE' THEN to_jsonb(OLD) ELSE to_jsonb(NEW) END;
  BEGIN
    tid := NULLIF(row_data->>'tenant_id', '')::uuid;
  EXCEPTION WHEN others THEN
    tid := NULL;
  END;

  -- Platform/admin notifications are never emitted on a tenant topic.
  IF TG_TABLE_NAME = 'notifications'
     AND lower(COALESCE(row_data->>'scope', 'tenant')) <> 'tenant' THEN
    tid := NULL;
  END IF;

  rid := COALESCE(row_data->>'id', row_data->>'assignment_id');
  IF tid IS NOT NULL THEN
    INSERT INTO public.leadx_event_log(tenant_id, actor_type, action, resource_type, resource_id, summary)
    VALUES (tid, 'system', lower('db.' || TG_TABLE_NAME || '.' || TG_OP), TG_TABLE_NAME, rid,
            initcap(replace(lower(TG_TABLE_NAME), '_', ' ')) || ' ' || lower(TG_OP));
  END IF;

  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;

-- Deliver the next part (at most p_limit businesses) of one order in one transaction.
-- Safe to repeat: a business leaves 'waiting' in the same transaction that delivers and charges it.
CREATE OR REPLACE FUNCTION public.leadx_bulk_deliver(p_order_id uuid, p_limit integer DEFAULT 500)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  o public.bulk_orders%ROWTYPE;
  v_period date := date_trunc('month', now())::date;
  v_quota integer;
  v_room integer;
  v_stage uuid;
  v_new integer := 0;
  v_seen integer := 0;
  v_status text;
BEGIN
  SELECT * INTO o FROM bulk_orders WHERE id = p_order_id FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('status', 'missing'); END IF;
  IF o.status <> 'delivering' THEN
    RETURN jsonb_build_object('status', o.status, 'delivered', o.delivered, 'new', 0);
  END IF;

  -- Same quota rule and lock order as reserve_tenant_lead_slot and tenant_quota_remaining.
  SELECT leads_per_month_limit INTO v_quota FROM tenants WHERE id = o.tenant_id FOR UPDATE;
  INSERT INTO usage_log (tenant_id, period) VALUES (o.tenant_id, v_period) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT COALESCE(v_quota, 0) + COALESCE(rollover_credits, 0) - COALESCE(leads_delivered, 0) - COALESCE(quota_reserved, 0)
    INTO v_quota FROM usage_log WHERE tenant_id = o.tenant_id AND period = v_period FOR UPDATE;
  v_room := LEAST(o.requested - o.delivered, GREATEST(v_quota, 0));

  IF v_room <= 0 THEN
    v_status := CASE WHEN o.delivered >= o.requested THEN 'completed' ELSE 'quota' END;
    UPDATE bulk_orders SET status = v_status, list_ready_at = COALESCE(list_ready_at, now()), updated_at = now() WHERE id = o.id;
    RETURN jsonb_build_object('status', v_status, 'delivered', o.delivered, 'new', 0);
  END IF;

  PERFORM set_config('leadx.bulk', 'on', true);
  PERFORM seed_default_stages(o.tenant_id);
  SELECT id INTO v_stage FROM pipeline_stages WHERE tenant_id = o.tenant_id
   ORDER BY (lower(slug) IN ('new', 'lead', 'inbox')) DESC, position LIMIT 1;

  CREATE TEMP TABLE _part ON COMMIT DROP AS
  SELECT i.source_id, i.seq, i.lead, NULL::uuid AS lead_id, NULL::text AS state, NULL::text AS reason,
         i.lead->>'fingerprint' AS fp, i.lead->>'phone_normalized' AS phone, i.lead->>'phone_e164' AS e164,
         lower(i.lead->>'email') AS email, lower(i.lead->>'website_domain') AS domain, lower(i.lead->>'city') AS city,
         NULL::uuid AS assignment_id
    FROM bulk_order_items i WHERE i.order_id = o.id AND i.state = 'waiting' ORDER BY i.seq LIMIT p_limit;
  SELECT count(*) INTO v_seen FROM _part;

  UPDATE _part p SET state = 'rejected', reason = 'opted_out'
   WHERE EXISTS (SELECT 1 FROM global_opt_out g WHERE g.phone_normalized = p.phone)
      OR EXISTS (SELECT 1 FROM global_opt_out g WHERE lower(g.email) = p.email)
      OR EXISTS (SELECT 1 FROM global_opt_out g WHERE g.domain = p.domain)
      OR EXISTS (SELECT 1 FROM global_opt_out g WHERE g.fingerprint = p.fp);
  UPDATE _part p SET state = 'rejected', reason = 'on_your_block_list'
   WHERE p.state IS NULL AND (
         EXISTS (SELECT 1 FROM suppression_list s WHERE s.tenant_id = o.tenant_id AND s.phone_normalized = p.phone)
      OR EXISTS (SELECT 1 FROM suppression_list s WHERE s.tenant_id = o.tenant_id AND lower(s.email) = p.email)
      OR EXISTS (SELECT 1 FROM suppression_list s WHERE s.tenant_id = o.tenant_id AND s.domain = p.domain)
      OR EXISTS (SELECT 1 FROM suppression_list s WHERE s.tenant_id = o.tenant_id AND s.fingerprint = p.fp));

  -- The same business twice in this order: same phone, or same website in the same city.
  UPDATE _part p SET state = 'rejected', reason = 'duplicate'
   WHERE p.state IS NULL AND (
         EXISTS (SELECT 1 FROM _part q WHERE q.state IS NULL AND q.seq < p.seq
                  AND (q.phone = p.phone OR q.fp = p.fp OR (q.domain = p.domain AND q.city IS NOT DISTINCT FROM p.city)))
      OR EXISTS (SELECT 1 FROM bulk_order_items d WHERE d.order_id = o.id AND d.state = 'delivered'
                  AND d.lead->>'website_domain' = p.domain AND lower(d.lead->>'city') IS NOT DISTINCT FROM p.city));

  -- Already in this customer's CRM. Companies this same order made are other branches, not old accounts.
  UPDATE _part p SET state = 'already_yours', reason = 'in_your_crm'
   WHERE p.state IS NULL AND (
         EXISTS (SELECT 1 FROM companies c WHERE c.tenant_id = o.tenant_id AND lower(c.domain) = p.domain
                  AND c.status IN ('active', 'prospect', 'customer') AND c.custom_fields->>'bulk_order' IS DISTINCT FROM o.id::text)
      OR EXISTS (SELECT 1 FROM companies c WHERE c.tenant_id = o.tenant_id AND c.phone IN (p.phone, p.e164)
                  AND c.status IN ('active', 'prospect', 'customer') AND c.custom_fields->>'bulk_order' IS DISTINCT FROM o.id::text)
      OR EXISTS (SELECT 1 FROM contacts c WHERE c.tenant_id = o.tenant_id AND lower(c.email) = p.email
                  AND c.status <> 'archived' AND c.custom_fields->>'bulk_order' IS DISTINCT FROM o.id::text));

  -- Find or create the shared business record. An existing record keeps its own facts; only empty ones are filled.
  UPDATE _part p SET lead_id = g.id FROM leads_global g WHERE p.state IS NULL AND g.fingerprint = p.fp;
  UPDATE _part p SET lead_id = g.id FROM leads_global g WHERE p.state IS NULL AND p.lead_id IS NULL AND g.phone_normalized = p.phone;
  INSERT INTO leads_global (fingerprint, phone_normalized, phone_e164, name, name_normalized, address, city, state, website, website_domain,
                            category, email, email_status, source, source_url, raw_data, source_provenance)
  SELECT p.fp, p.phone, p.e164, p.lead->>'name', lower(p.lead->>'name'), p.lead->>'address', p.lead->>'city', p.lead->>'state',
         p.lead->>'website', p.lead->>'website_domain', p.lead->>'category',
         p.email, CASE WHEN p.email IS NOT NULL THEN 'unknown' END,
         p.lead->>'source', p.lead->>'source_url', COALESCE(p.lead->'raw_data', '{}'::jsonb),
         jsonb_build_object(p.lead->>'source', jsonb_build_object('url', p.lead->>'source_url', 'first_seen_at', now()))
    FROM _part p WHERE p.state IS NULL AND p.lead_id IS NULL ORDER BY p.fp
  ON CONFLICT DO NOTHING;
  UPDATE _part p SET lead_id = g.id FROM leads_global g WHERE p.state IS NULL AND p.lead_id IS NULL AND g.fingerprint = p.fp;
  UPDATE _part p SET lead_id = g.id FROM leads_global g WHERE p.state IS NULL AND p.lead_id IS NULL AND g.phone_normalized = p.phone;
  UPDATE leads_global g SET email = COALESCE(g.email, p.email), website = COALESCE(g.website, p.lead->>'website'),
         website_domain = COALESCE(g.website_domain, p.domain), last_discovered_at = now()
    FROM _part p WHERE p.state IS NULL AND g.id = p.lead_id
     AND ((g.email IS NULL AND p.email IS NOT NULL) OR (g.website IS NULL AND p.lead->>'website' IS NOT NULL));
  -- A register that names the owner. Website reading later keeps it unless the site names someone else.
  INSERT INTO enrichment (lead_id, owner_name)
  SELECT p.lead_id, p.lead->>'owner_name' FROM _part p
   WHERE p.state IS NULL AND p.lead_id IS NOT NULL AND p.lead->>'owner_name' IS NOT NULL
  ON CONFLICT (lead_id) DO NOTHING;

  UPDATE _part p SET state = 'rejected', reason = 'duplicate'
   WHERE p.state IS NULL AND EXISTS (SELECT 1 FROM _part q WHERE q.state IS NULL AND q.lead_id = p.lead_id AND q.seq < p.seq);
  UPDATE _part p SET state = 'rejected', reason = 'closed'
    FROM leads_global g WHERE p.state IS NULL AND g.id = p.lead_id AND g.business_status = 'CLOSED';
  UPDATE _part p SET state = CASE WHEN a.assignment_idempotency_key LIKE 'bulk:' || o.id || ':%' THEN 'rejected' ELSE 'already_yours' END,
                     reason = CASE WHEN a.assignment_idempotency_key LIKE 'bulk:' || o.id || ':%' THEN 'duplicate' ELSE 'delivered_before' END
    FROM lead_assignments a WHERE p.state IS NULL AND a.tenant_id = o.tenant_id AND a.lead_id = p.lead_id;
  -- Bulk leads are shared, so a business another customer holds exclusively is left out.
  UPDATE _part p SET state = 'rejected', reason = 'held_exclusively'
   WHERE p.state IS NULL AND EXISTS (
     SELECT 1 FROM lead_assignments a LEFT JOIN icp_profiles icp ON icp.id = a.icp_id
      WHERE a.lead_id = p.lead_id AND a.tenant_id <> o.tenant_id AND a.status NOT IN ('rejected', 'expired')
        AND (a.exclusive_until > now() OR lower(COALESCE(icp.exclusivity, 'shared')) = 'exclusive'));
  UPDATE _part SET state = 'rejected', reason = 'could_not_save' WHERE state IS NULL AND lead_id IS NULL;

  WITH pick AS (SELECT * FROM _part WHERE state IS NULL ORDER BY seq LIMIT v_room),
  ins AS (
    INSERT INTO lead_assignments (lead_id, tenant_id, vertical, geo_tags, tier, delivered_at, delivery_channel, delivery_status,
                                  status, stage_id, stage_slug, crm_status, assignment_idempotency_key)
    SELECT p.lead_id, o.tenant_id, o.vertical, array_remove(ARRAY[p.lead->>'city', p.lead->>'state', o.country], NULL),
           p.lead->>'tier', now(), 'portal', 'delivered', 'new', v_stage, 'new', 'saved', 'bulk:' || o.id || ':' || p.lead_id
      FROM pick p
    ON CONFLICT (lead_id, tenant_id) DO NOTHING
    RETURNING id, lead_id)
  UPDATE _part p SET state = 'delivered', assignment_id = ins.id FROM ins WHERE p.lead_id = ins.lead_id AND p.state IS NULL;
  SELECT count(*) INTO v_new FROM _part WHERE state = 'delivered';

  INSERT INTO companies (tenant_id, name, domain, website, phone, address, city, state, country, industry, status, tags, source, source_lead_id, custom_fields)
  SELECT o.tenant_id, p.lead->>'name', p.domain, p.lead->>'website', COALESCE(p.e164, p.phone), p.lead->>'address', p.lead->>'city',
         p.lead->>'state', o.country, COALESCE(p.lead->>'category', o.vertical), 'prospect', ARRAY['leadx', 'assigned'], p.lead->>'source',
         p.lead_id, jsonb_build_object('bulk_order', o.id)
    FROM _part p WHERE p.state = 'delivered' ORDER BY p.seq
  ON CONFLICT DO NOTHING;  -- another branch of the same company
  -- A branch without its own company row joins the company that has the same website.
  UPDATE lead_assignments a SET crm_company_id = c.id
    FROM _part p JOIN LATERAL (
      SELECT x.id FROM companies x WHERE x.tenant_id = o.tenant_id AND (x.source_lead_id = p.lead_id OR lower(x.domain) = p.domain)
       ORDER BY (x.source_lead_id = p.lead_id) DESC NULLS LAST LIMIT 1) c ON true
   WHERE p.state = 'delivered' AND a.id = p.assignment_id;
  WITH con AS (
    INSERT INTO contacts (tenant_id, company_id, email, phone, is_primary, status, source, source_lead_id, custom_fields)
    SELECT o.tenant_id, a.crm_company_id, p.email, COALESCE(p.e164, p.phone), COALESCE(c.source_lead_id = p.lead_id, false),
           'active', p.lead->>'source', p.lead_id, jsonb_build_object('bulk_order', o.id)
      FROM _part p JOIN lead_assignments a ON a.id = p.assignment_id LEFT JOIN companies c ON c.id = a.crm_company_id
     WHERE p.state = 'delivered' AND (p.email IS NOT NULL OR p.phone IS NOT NULL)
    RETURNING id, source_lead_id)
  UPDATE lead_assignments a SET crm_contact_id = con.id FROM con, _part p
   WHERE p.lead_id = con.source_lead_id AND p.state = 'delivered' AND a.id = p.assignment_id;

  INSERT INTO scores (lead_id, deterministic_score, total_score, tier, reasoning)
  SELECT p.lead_id, (p.lead->>'score')::int, (p.lead->>'score')::int, p.lead->>'tier', p.lead->>'reasoning'
    FROM _part p WHERE p.state = 'delivered' AND p.lead ? 'score'
  ON CONFLICT (lead_id) DO NOTHING;

  UPDATE bulk_order_items i SET state = p.state, reason = p.reason, lead_id = p.lead_id, assignment_id = p.assignment_id
    FROM _part p WHERE p.state IS NOT NULL AND i.order_id = o.id AND i.source_id = p.source_id;
  UPDATE usage_log SET leads_delivered = leads_delivered + v_new,
         tier_a_count = tier_a_count + (SELECT count(*) FROM _part WHERE state = 'delivered' AND lead->>'tier' = 'A'),
         tier_b_count = tier_b_count + (SELECT count(*) FROM _part WHERE state = 'delivered' AND lead->>'tier' = 'B'),
         tier_c_count = tier_c_count + (SELECT count(*) FROM _part WHERE state = 'delivered' AND lead->>'tier' = 'C'),
         updated_at = now()
   WHERE tenant_id = o.tenant_id AND period = v_period;

  o.delivered := o.delivered + v_new;
  v_status := CASE
    WHEN o.delivered >= o.requested THEN 'completed'
    WHEN v_new >= v_quota THEN 'quota'
    WHEN EXISTS (SELECT 1 FROM bulk_order_items WHERE order_id = o.id AND state = 'waiting') THEN 'delivering'
    WHEN o.source_done THEN 'completed'
    ELSE 'finding' END;
  UPDATE bulk_orders SET delivered = o.delivered, status = v_status, updated_at = now(),
         list_ready_at = CASE WHEN v_status IN ('completed', 'quota') THEN COALESCE(list_ready_at, now()) ELSE list_ready_at END
   WHERE id = o.id;
  INSERT INTO leadx_event_log (tenant_id, actor_type, action, resource_type, resource_id, summary, metadata)
  VALUES (o.tenant_id, 'system', 'db.lead_assignments.insert', 'lead_assignments', o.id::text, v_new || ' leads delivered', jsonb_build_object('count', v_new));
  PERFORM set_config('leadx.bulk', '', true);
  RETURN jsonb_build_object('status', v_status, 'delivered', o.delivered, 'new', v_new, 'seen', v_seen);
END $$;

-- What happened to every business in one order. The states always add up to "found".
CREATE OR REPLACE FUNCTION public.leadx_bulk_receipt(p_order_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT jsonb_build_object(
    'found', count(*), 'delivered', count(*) FILTER (WHERE state = 'delivered'), 'rejected', count(*) FILTER (WHERE state = 'rejected'),
    'already_yours', count(*) FILTER (WHERE state = 'already_yours'), 'waiting', count(*) FILTER (WHERE state = 'waiting'),
    'with_website', count(*) FILTER (WHERE state = 'delivered' AND lead->>'website' IS NOT NULL),
    'filled_in', count(*) FILTER (WHERE state = 'delivered' AND filled_at IS NOT NULL),
    'reasons', COALESCE((SELECT jsonb_object_agg(reason, n) FROM (SELECT reason, count(*) n FROM bulk_order_items
                          WHERE order_id = p_order_id AND state = 'rejected' GROUP BY reason) r), '{}'::jsonb))
  FROM bulk_order_items WHERE order_id = p_order_id
$$;

-- One page of an export, by assignment id, so any number of rows can be streamed. p_order_id limits it to one bulk order.
CREATE OR REPLACE FUNCTION public.leadx_export_leads(p_tenant_id uuid, p_after uuid DEFAULT NULL, p_limit integer DEFAULT 2000,
                                                     p_order_id uuid DEFAULT NULL, p_stage text DEFAULT NULL, p_tier text DEFAULT NULL)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT COALESCE(jsonb_agg(to_jsonb(x) ORDER BY x.id), '[]'::jsonb) FROM (
    SELECT a.id, g.name AS company, COALESCE(g.phone_e164, g.phone_normalized, e.phone_from_web) AS phone, COALESCE(e.email, g.email) AS email,
           COALESCE(g.email_status, 'unknown') AS email_status, g.website, e.owner_name AS owner, g.address, g.city, g.state,
           COALESCE(g.category, a.vertical) AS industry, COALESCE(a.tier, s.tier) AS tier, s.total_score AS score, ps.name AS stage,
           e.booking_platform AS booking, a.priority, g.source, a.delivered_at
      FROM lead_assignments a
      JOIN leads_global g ON g.id = a.lead_id
      LEFT JOIN enrichment e ON e.lead_id = g.id
      LEFT JOIN scores s ON s.lead_id = g.id
      LEFT JOIN pipeline_stages ps ON ps.id = a.stage_id
     WHERE a.tenant_id = p_tenant_id AND (p_after IS NULL OR a.id > p_after)
       AND (p_order_id IS NULL OR a.id IN (SELECT i.assignment_id FROM bulk_order_items i JOIN bulk_orders o ON o.id = i.order_id
                                            WHERE i.order_id = p_order_id AND i.state = 'delivered' AND o.tenant_id = p_tenant_id))
       AND (p_stage IS NULL OR ps.slug = p_stage OR ps.name = p_stage) AND (p_tier IS NULL OR COALESCE(a.tier, s.tier) = p_tier)
     ORDER BY a.id LIMIT LEAST(GREATEST(p_limit, 1), 5000)) x
$$;

REVOKE ALL ON FUNCTION public.leadx_export_leads(uuid, uuid, integer, uuid, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_export_leads(uuid, uuid, integer, uuid, text, text) TO service_role;
REVOKE ALL ON FUNCTION public.leadx_bulk_deliver(uuid, integer), public.leadx_bulk_receipt(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_bulk_deliver(uuid, integer), public.leadx_bulk_receipt(uuid) TO service_role;

NOTIFY pgrst, 'reload schema';
