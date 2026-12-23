-- Fair job queue, customer API keys, job archive and an optional shared-lead limit. All additive.

CREATE OR REPLACE FUNCTION public.leadx_claim_next_job(p_worker_id text, p_kinds text[] DEFAULT NULL)
RETURNS SETOF public.jobs LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE r public.jobs%rowtype; v_lease_seconds integer := GREATEST(30, COALESCE(NULLIF(current_setting('app.job_lease_seconds', true), '')::integer, 2700));
BEGIN
  -- Priority first; then the customer with the fewest jobs already running, so one big order cannot starve the rest.
  SELECT j.* INTO r FROM public.jobs j
    LEFT JOIN (SELECT tenant_id, count(*) AS n FROM public.jobs WHERE status = 'running' GROUP BY tenant_id) busy
      ON busy.tenant_id = j.tenant_id
   WHERE j.status = 'queued' AND j.run_after <= now()
     AND (p_kinds IS NULL OR j.kind = ANY(p_kinds))
   ORDER BY j.priority DESC, COALESCE(busy.n, 0), j.created_at
   FOR UPDATE OF j SKIP LOCKED LIMIT 1;
  IF r.id IS NULL THEN RETURN; END IF;
  UPDATE public.jobs SET status='running', locked_by=p_worker_id, locked_at=now(), lease_renewed_at=now(),
    lease_expires_at=now() + make_interval(secs => v_lease_seconds), started_at=COALESCE(started_at, now()),
    attempts=COALESCE(attempts,0)+1, error_category=NULL, dependency_outcome='claimed'
   WHERE id=r.id AND status='queued' RETURNING * INTO r;
  INSERT INTO public.job_attempts(job_id,tenant_id,attempt,owner,lease_expires_at)
    VALUES(r.id,r.tenant_id,r.attempts,p_worker_id,r.lease_expires_at)
    ON CONFLICT(job_id,attempt) DO NOTHING;
  RETURN NEXT r;
END $$;
REVOKE ALL ON FUNCTION public.leadx_claim_next_job(text,text[]) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_claim_next_job(text,text[]) TO service_role;

CREATE TABLE IF NOT EXISTS public.leadx_api_keys (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
  key_hash text NOT NULL UNIQUE,
  label text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz,
  revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_leadx_api_keys_tenant ON public.leadx_api_keys(tenant_id);
ALTER TABLE public.leadx_api_keys ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.leadx_api_keys FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.leadx_api_keys TO service_role;

-- One optional row. No row, or NULL, means no limit.
CREATE TABLE IF NOT EXISTS public.leadx_limits (
  id boolean PRIMARY KEY DEFAULT true CHECK (id),
  max_customers_per_lead integer CHECK (max_customers_per_lead > 0)
);
ALTER TABLE public.leadx_limits ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.leadx_limits FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.leadx_limits TO service_role;

CREATE TABLE IF NOT EXISTS public.jobs_archive (
  id uuid PRIMARY KEY,
  tenant_id uuid,
  data jsonb NOT NULL,
  archived_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.jobs_archive ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.jobs_archive FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.jobs_archive TO service_role;

-- Finished jobs older than p_days move to the archive with their attempts. Jobs that hold quota accounting stay.
CREATE OR REPLACE FUNCTION public.leadx_archive_jobs(p_days integer, p_limit integer DEFAULT 5000)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE moved integer;
BEGIN
  IF p_days IS NULL OR p_days < 30 THEN RETURN 0; END IF;
  WITH old AS (
    SELECT j.id FROM jobs j
     WHERE j.status IN ('done', 'completed', 'failed', 'cancelled') AND j.created_at < now() - make_interval(days => p_days)
       AND NOT EXISTS (SELECT 1 FROM job_operations q WHERE q.job_id = j.id)
     ORDER BY j.created_at LIMIT LEAST(GREATEST(p_limit, 1), 20000) FOR UPDATE SKIP LOCKED),
  saved AS (
    INSERT INTO jobs_archive (id, tenant_id, data)
    SELECT j.id, j.tenant_id, to_jsonb(j) || jsonb_build_object('attempt_log',
             (SELECT COALESCE(jsonb_agg(to_jsonb(t)), '[]'::jsonb) FROM job_attempts t WHERE t.job_id = j.id))
      FROM jobs j JOIN old USING (id)
    ON CONFLICT (id) DO NOTHING RETURNING id)
  DELETE FROM jobs j USING saved WHERE j.id = saved.id;
  GET DIAGNOSTICS moved = ROW_COUNT;
  RETURN moved;
END $$;
REVOKE ALL ON FUNCTION public.leadx_archive_jobs(integer, integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_archive_jobs(integer, integer) TO service_role;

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
  -- Optional platform rule: one business goes to at most this many customers.
  UPDATE _part p SET state = 'rejected', reason = 'shared_limit'
   WHERE p.state IS NULL AND (SELECT count(DISTINCT a.tenant_id) FROM lead_assignments a
            WHERE a.lead_id = p.lead_id AND a.tenant_id <> o.tenant_id AND a.status NOT IN ('rejected', 'expired'))
         >= (SELECT max_customers_per_lead FROM leadx_limits);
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
      -- Two lookups, each with its own index: one OR query read every company of a large customer for every lead.
      SELECT u.id FROM (
        (SELECT x.id, 1 AS r FROM companies x WHERE x.source_lead_id = p.lead_id AND x.tenant_id = o.tenant_id LIMIT 1)
        UNION ALL
        (SELECT x.id, 2 AS r FROM companies x WHERE x.tenant_id = o.tenant_id AND lower(x.domain) = p.domain AND x.domain IS NOT NULL LIMIT 1)
      ) u ORDER BY u.r LIMIT 1) c ON true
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
REVOKE ALL ON FUNCTION public.leadx_bulk_deliver(uuid, integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_bulk_deliver(uuid, integer) TO service_role;

-- Lets the duplicate check inside a large order look a website up instead of reading every delivered row.
CREATE INDEX IF NOT EXISTS idx_bulk_items_delivered_domain ON public.bulk_order_items (order_id, (lead->>'website_domain')) WHERE state = 'delivered';

-- One row per customer for the admin health screen: what they got this week and what went wrong.
CREATE OR REPLACE FUNCTION public.leadx_customer_health(p_limit integer DEFAULT 500)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  WITH week AS (SELECT tenant_id, count(*) AS n FROM lead_assignments WHERE delivered_at >= now() - interval '7 days' GROUP BY 1),
       month AS (SELECT tenant_id, count(*) AS n FROM lead_assignments WHERE delivered_at >= date_trunc('month', now()) GROUP BY 1),
       bad AS (SELECT tenant_id, count(*) AS n FROM bad_lead_reports
                WHERE created_at >= now() - interval '7 days' AND status <> 'rejected' GROUP BY 1),
       failed AS (SELECT tenant_id, count(*) AS n FROM jobs WHERE status = 'failed' AND created_at >= now() - interval '7 days' GROUP BY 1)
  SELECT COALESCE(jsonb_agg(to_jsonb(x)), '[]'::jsonb) FROM (
    SELECT t.id AS tenant_id, t.name, t.plan, t.leads_per_month_limit AS month_limit,
           COALESCE(month.n, 0) AS month_delivered, COALESCE(week.n, 0) AS week_delivered, COALESCE(bad.n, 0) AS week_bad,
           GREATEST(COALESCE(week.n, 0) - COALESCE(bad.n, 0), 0) AS week_good, COALESCE(failed.n, 0) AS week_failed_jobs
      FROM tenants t
      LEFT JOIN week ON week.tenant_id = t.id LEFT JOIN month ON month.tenant_id = t.id
      LEFT JOIN bad ON bad.tenant_id = t.id LEFT JOIN failed ON failed.tenant_id = t.id
     ORDER BY COALESCE(failed.n, 0) DESC, GREATEST(COALESCE(week.n, 0) - COALESCE(bad.n, 0), 0), t.name
     LIMIT LEAST(GREATEST(p_limit, 1), 5000)) x
$$;
REVOKE ALL ON FUNCTION public.leadx_customer_health(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_customer_health(integer) TO service_role;

NOTIFY pgrst, 'reload schema';
