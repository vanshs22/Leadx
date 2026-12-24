-- Lead bank: every business found is kept and sold again under fair reuse rules. Additive: no table, column or row is removed.

ALTER TABLE public.leadx_limits
  ADD COLUMN IF NOT EXISTS max_same_category integer NOT NULL DEFAULT 3 CHECK (max_same_category > 0),  -- customers that sell the same thing, ever
  ADD COLUMN IF NOT EXISTS max_per_window integer NOT NULL DEFAULT 3 CHECK (max_per_window > 0),        -- new customers in window_days
  ADD COLUMN IF NOT EXISTS window_days integer NOT NULL DEFAULT 90 CHECK (window_days > 0),
  ADD COLUMN IF NOT EXISTS min_gap_days integer NOT NULL DEFAULT 14 CHECK (min_gap_days >= 0);
UPDATE public.leadx_limits SET max_customers_per_lead = 12 WHERE max_customers_per_lead = 5;  -- a limit someone chose stays

-- Same rule as _norm_offer in quality.py, with one group for sellers that did not say what they sell.
CREATE OR REPLACE FUNCTION public.leadx_norm_offer(p_offer text)
RETURNS text LANGUAGE sql IMMUTABLE SET search_path = public AS $$
  SELECT CASE WHEN v IN ('', 'default', 'general', 'generic', 'unknown', 'any', 'all', 'shared', 'lead_gen_service', 'lead_generation', 'service')
              THEN 'generic' ELSE v END
    FROM (SELECT btrim(regexp_replace(lower(btrim(COALESCE(p_offer, ''))), '[ _]+', '_', 'g'), '_') AS v) x
$$;

-- One phone can belong to several businesses, so it only counts with the same name or street address.
CREATE OR REPLACE FUNCTION public.leadx_same_business(p_name text, p_address text, p_other_name text, p_other_address text)
RETURNS boolean LANGUAGE sql IMMUTABLE SET search_path = public AS $$
  SELECT COALESCE(lower(btrim(p_name)) = lower(btrim(p_other_name)), false)
      OR COALESCE(p_address ~ '^\s*\d' AND lower(btrim(p_address)) = lower(btrim(p_other_address)), false)
$$;

ALTER TABLE public.bulk_orders ADD COLUMN IF NOT EXISTS offer_category text;
CREATE OR REPLACE FUNCTION public.leadx_order_offer()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
BEGIN
  SELECT i.offer_category INTO NEW.offer_category FROM icp_profiles i
   WHERE i.tenant_id = NEW.tenant_id AND leadx_norm_offer(i.offer_category) <> 'generic'
   ORDER BY i.active DESC, (lower(i.vertical) = lower(NEW.vertical)) DESC, i.created_at DESC LIMIT 1;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_order_offer ON public.bulk_orders;
CREATE TRIGGER trg_order_offer BEFORE INSERT ON public.bulk_orders FOR EACH ROW WHEN (NEW.offer_category IS NULL) EXECUTE FUNCTION public.leadx_order_offer();

-- Why each business may not go to this customer now; NULL means it may. Reads only: a sale must hold the lock that leadx_lead_reuse_ok takes.
CREATE OR REPLACE FUNCTION public.leadx_reuse_reasons(p_leads uuid[], p_tenant_id uuid, p_offer text)
RETURNS TABLE (lead_id uuid, reason text) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public SET jit = off AS $$
  SELECT g.id, CASE
      WHEN g.business_status LIKE '%CLOSED%' THEN 'closed'
      WHEN EXISTS (SELECT 1 FROM global_opt_out o WHERE o.phone_normalized = g.phone_normalized)
        OR EXISTS (SELECT 1 FROM global_opt_out o WHERE lower(o.email) = lower(g.email))
        OR EXISTS (SELECT 1 FROM global_opt_out o WHERE o.domain = lower(g.website_domain))
        OR EXISTS (SELECT 1 FROM global_opt_out o WHERE o.fingerprint = g.fingerprint) THEN 'opted_out'
      WHEN EXISTS (SELECT 1 FROM suppression_list s WHERE s.tenant_id = p_tenant_id AND s.phone_normalized = g.phone_normalized)
        OR EXISTS (SELECT 1 FROM suppression_list s WHERE s.tenant_id = p_tenant_id AND lower(s.email) = lower(g.email))
        OR EXISTS (SELECT 1 FROM suppression_list s WHERE s.tenant_id = p_tenant_id AND s.domain = lower(g.website_domain))
        OR EXISTS (SELECT 1 FROM suppression_list s WHERE s.tenant_id = p_tenant_id AND s.fingerprint = g.fingerprint) THEN 'on_your_block_list'
      WHEN sold.held THEN 'held_exclusively'
      WHEN sold.customers >= l.max_customers_per_lead THEN 'shared_limit'
      WHEN sold.same >= l.max_same_category THEN 'category_limit'
      WHEN sold.recent >= l.max_per_window THEN 'window_limit'
      WHEN sold.last_at > now() - make_interval(days => l.min_gap_days) THEN 'sold_recently'
    END
    FROM unnest(p_leads) x(id) JOIN leads_global g ON g.id = x.id
    LEFT JOIN (SELECT * FROM leadx_limits LIMIT 1) l ON true  -- one row; said so, or it is planned as thousands
    CROSS JOIN LATERAL (
      SELECT count(DISTINCT s.tenant_id) AS customers, count(DISTINCT s.tenant_id) FILTER (WHERE s.same) AS same,
             count(DISTINCT s.tenant_id) FILTER (WHERE s.at > now() - make_interval(days => l.window_days)) AS recent,
             max(s.at) AS last_at, COALESCE(bool_or(s.same AND s.exclusive AND s.status <> 'expired'), false) AS held
        FROM (SELECT a.tenant_id, a.status, COALESCE(a.delivered_at, a.created_at) AS at,
                     leadx_norm_offer(COALESCE(NULLIF(a.offer_category, ''), i.offer_category)) = leadx_norm_offer(p_offer) AS same,
                     COALESCE(a.exclusive_until > now(), false) OR lower(COALESCE(i.exclusivity, 'shared')) = 'exclusive' AS exclusive
                FROM lead_assignments a LEFT JOIN icp_profiles i ON i.id = a.icp_id
               WHERE a.lead_id = g.id AND a.tenant_id IS DISTINCT FROM p_tenant_id AND a.status <> 'rejected') s) sold  -- an expired sale still happened
$$;

-- The same answer for one business, and nobody else can sell it until this transaction ends.
CREATE OR REPLACE FUNCTION public.leadx_lead_reuse_ok(p_lead_id uuid, p_tenant_id uuid, p_offer text DEFAULT NULL)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = public SET jit = off AS $$
BEGIN
  PERFORM 1 FROM leads_global WHERE id = p_lead_id FOR NO KEY UPDATE;  -- a row lock: no limit on how many
  RETURN (SELECT r.reason FROM leadx_reuse_reasons(ARRAY[p_lead_id], p_tenant_id, p_offer) r);
END $$;

-- assign_lead checks and inserts in two requests, so the check is repeated in the transaction of the insert. Bulk parts check their own set.
CREATE OR REPLACE FUNCTION public.leadx_assignment_reuse()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE v_reason text;
BEGIN
  -- Saving again what the customer already has is not a new sale (an upsert fires this too).
  IF EXISTS (SELECT 1 FROM lead_assignments WHERE lead_id = NEW.lead_id AND tenant_id = NEW.tenant_id) THEN RETURN NEW; END IF;
  -- Customer row before business row, the order bulk parts use, so the two cannot block each other.
  PERFORM 1 FROM tenants WHERE id = NEW.tenant_id FOR NO KEY UPDATE;
  v_reason := leadx_lead_reuse_ok(NEW.lead_id, NEW.tenant_id,
    COALESCE(NULLIF(NEW.offer_category, ''), (SELECT offer_category FROM icp_profiles WHERE id = NEW.icp_id)));
  IF v_reason IS NOT NULL THEN RAISE EXCEPTION 'leadx_reuse:%', v_reason USING ERRCODE = 'P0001'; END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_assignment_reuse ON public.lead_assignments;
CREATE TRIGGER trg_assignment_reuse BEFORE INSERT ON public.lead_assignments FOR EACH ROW
  WHEN (NEW.assignment_idempotency_key IS NULL OR NEW.assignment_idempotency_key NOT LIKE 'bulk:%') EXECUTE FUNCTION public.leadx_assignment_reuse();

-- Same function as before: leftovers go to the bank first.
CREATE OR REPLACE FUNCTION public.leadx_bulk_tidy(p_order_id uuid)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE v_gone integer;
BEGIN
  PERFORM 1 FROM bulk_orders WHERE id = p_order_id AND status = 'completed' FOR UPDATE;
  IF NOT FOUND THEN RETURN 0; END IF;
  WITH w AS (
    SELECT DISTINCT ON (i.lead->>'fingerprint') i.lead, i.lead->>'fingerprint' AS fp, i.lead->>'phone_normalized' AS phone
      FROM bulk_order_items i WHERE i.order_id = p_order_id AND i.state = 'waiting' AND i.lead->>'fingerprint' IS NOT NULL ORDER BY 2, i.seq),
  n AS (
    SELECT w.*, row_number() OVER (PARTITION BY w.phone ORDER BY w.fp) AS nth, g.id AS owner_id,
           first_value(w.lead) OVER (PARTITION BY w.phone ORDER BY w.fp) AS first_lead, g.name AS g_name, g.address AS g_address
      FROM w LEFT JOIN leads_global g ON g.phone_normalized = w.phone),
  ins AS (
    INSERT INTO leads_global (fingerprint, phone_normalized, phone_e164, name, name_normalized, address, city, state, website, website_domain,
                              category, email, email_status, source, source_url, raw_data, source_provenance)
    SELECT n.fp, CASE WHEN n.owner_id IS NULL AND n.nth = 1 THEN n.phone END, n.lead->>'phone_e164', n.lead->>'name', lower(n.lead->>'name'),
           n.lead->>'address', n.lead->>'city', n.lead->>'state', n.lead->>'website', n.lead->>'website_domain', n.lead->>'category',
           n.lead->>'email', CASE WHEN n.lead->>'email' IS NOT NULL THEN 'unknown' END, n.lead->>'source', n.lead->>'source_url',
           COALESCE(n.lead->'raw_data', '{}'::jsonb) || jsonb_strip_nulls(jsonb_build_object('phone_normalized', n.phone)),
           jsonb_build_object(n.lead->>'source', jsonb_build_object('url', n.lead->>'source_url', 'first_seen_at', now()))
      FROM n WHERE n.phone IS NULL OR NOT (
             (n.owner_id IS NOT NULL AND leadx_same_business(n.g_name, n.g_address, n.lead->>'name', n.lead->>'address'))
          OR (n.nth > 1 AND leadx_same_business(n.first_lead->>'name', n.first_lead->>'address', n.lead->>'name', n.lead->>'address')))
     ORDER BY n.fp
    ON CONFLICT DO NOTHING RETURNING id, fingerprint),
  own AS (
    INSERT INTO enrichment (lead_id, owner_name) SELECT ins.id, w.lead->>'owner_name' FROM ins JOIN w ON w.fp = ins.fingerprint
     WHERE w.lead->>'owner_name' IS NOT NULL ON CONFLICT (lead_id) DO NOTHING)
  INSERT INTO scores (lead_id, deterministic_score, total_score, tier, reasoning)
  SELECT ins.id, (w.lead->>'score')::int, (w.lead->>'score')::int, w.lead->>'tier', w.lead->>'reasoning'
    FROM ins JOIN w ON w.fp = ins.fingerprint WHERE w.lead ? 'score' ON CONFLICT (lead_id) DO NOTHING;
  DELETE FROM bulk_order_items WHERE order_id = p_order_id AND state = 'waiting';
  GET DIAGNOSTICS v_gone = ROW_COUNT;
  UPDATE bulk_orders SET unused = unused + v_gone WHERE id = p_order_id AND v_gone > 0;
  RETURN v_gone;
END $$;

-- Fill the waiting list of an order up to p_n businesses from the bank. Returns how many wait afterwards, so a repeat after a crash adds nothing.
CREATE INDEX IF NOT EXISTS idx_leads_global_bank ON public.leads_global (lower(category), (raw_data->>'country'), lower(city));
CREATE OR REPLACE FUNCTION public.leadx_bulk_from_bank(p_order_id uuid, p_n integer)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public SET jit = off AS $$
DECLARE
  o public.bulk_orders%ROWTYPE;
  v_ids uuid[]; v_waiting integer; v_seq integer; v_new integer; v_at integer := 0; v_step integer;
BEGIN
  SELECT * INTO o FROM bulk_orders WHERE id = p_order_id FOR UPDATE;
  IF NOT FOUND THEN RETURN 0; END IF;
  SELECT count(*) FILTER (WHERE state = 'waiting'), COALESCE(max(seq) + 1, 0) INTO v_waiting, v_seq FROM bulk_order_items WHERE order_id = o.id;
  IF v_waiting >= p_n THEN RETURN v_waiting; END IF;
  -- Fewest customers first, then the longest since the last sale, then the best score.
  SELECT array_agg(g.id ORDER BY s.sold, s.last_at NULLS FIRST, sc.total_score DESC NULLS LAST,
                   COALESCE(g.last_verified_at, g.last_discovered_at) DESC NULLS LAST, g.id) INTO v_ids
    FROM leads_global g LEFT JOIN scores sc ON sc.lead_id = g.id
    CROSS JOIN LATERAL (SELECT count(DISTINCT a.tenant_id) AS sold, max(COALESCE(a.delivered_at, a.created_at)) AS last_at, COALESCE(bool_or(a.tenant_id = o.tenant_id), false) AS mine
                          FROM lead_assignments a WHERE a.lead_id = g.id) s
   WHERE lower(g.category) = lower(o.vertical) AND g.raw_data->>'country' = o.country AND NOT s.mine
     AND (o.city IS NULL OR lower(g.city) = lower(o.city))
     AND (o.region IS NULL OR upper(replace(g.state, o.country || '-', '')) = upper(replace(o.region, o.country || '-', '')))
     AND CASE o.require_contact WHEN 'phone' THEN COALESCE(g.phone_normalized, g.raw_data->>'phone_normalized') IS NOT NULL
              WHEN 'email' THEN g.email IS NOT NULL AND COALESCE(g.email_status, '') <> 'invalid' WHEN 'website' THEN g.website IS NOT NULL
              ELSE COALESCE(g.phone_normalized, g.raw_data->>'phone_normalized', g.email, g.website) IS NOT NULL END
     AND NOT EXISTS (SELECT 1 FROM bulk_order_items i WHERE i.order_id = o.id AND i.source_id = 'bank:' || g.id);
  v_step := GREATEST(p_n, 1000);
  WHILE v_waiting < p_n AND v_at < COALESCE(cardinality(v_ids), 0) LOOP
    INSERT INTO bulk_order_items (order_id, source_id, seq, lead)
    SELECT o.id, 'bank:' || g.id, v_seq + row_number() OVER (ORDER BY c.place)::int - 1, jsonb_strip_nulls(jsonb_build_object(
             'name', g.name, 'phone_normalized', COALESCE(g.phone_normalized, g.raw_data->>'phone_normalized'), 'phone_e164', g.phone_e164, 'website', g.website,
             'website_domain', g.website_domain, 'email', g.email, 'address', g.address, 'city', g.city, 'state', g.state, 'category', g.category,
             'source', g.source, 'source_url', g.source_url, 'owner_name', e.owner_name, 'fingerprint', g.fingerprint,
             'score', sc.total_score, 'tier', COALESCE(sc.tier, 'C'), 'reasoning', sc.reasoning, 'raw_data', jsonb_build_object('source_id', 'bank:' || g.id, 'country', o.country)))
      FROM unnest(v_ids[v_at + 1 : v_at + v_step]) WITH ORDINALITY c(id, place)
      JOIN leadx_reuse_reasons(v_ids[v_at + 1 : v_at + v_step], o.tenant_id, o.offer_category) r ON r.lead_id = c.id AND r.reason IS NULL
      JOIN leads_global g ON g.id = c.id LEFT JOIN enrichment e ON e.lead_id = g.id LEFT JOIN scores sc ON sc.lead_id = g.id
     ORDER BY c.place LIMIT p_n - v_waiting ON CONFLICT DO NOTHING;
    GET DIAGNOSTICS v_new = ROW_COUNT;
    v_waiting := v_waiting + v_new; v_seq := v_seq + v_new; v_at := v_at + v_step;
  END LOOP;
  RETURN v_waiting;
END $$;

ALTER TABLE public.global_discovery_coverage
  ADD COLUMN IF NOT EXISTS calls integer NOT NULL DEFAULT 0, ADD COLUMN IF NOT EXISTS calls_saved integer NOT NULL DEFAULT 0;

-- Bank size, and what a customer from a new seller category could get today.
CREATE OR REPLACE VIEW public.leadx_bank_stats WITH (security_invoker = true) AS
  SELECT lower(g.category) AS category, g.city, count(*) AS saved, count(*) FILTER (WHERE r.reason IS NULL) AS sellable_now
    FROM leads_global g LEFT JOIN leadx_reuse_reasons((SELECT array_agg(id) FROM leads_global), NULL, '-') r ON r.lead_id = g.id GROUP BY 1, 2;
REVOKE ALL ON public.leadx_bank_stats FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.leadx_bank_stats TO service_role;

-- Same function as before, and among equals the longest since the last sale comes first.
CREATE OR REPLACE FUNCTION public.leadx_rank_order(p_order_id uuid)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE v_count integer; v_first integer; v_ids text[]; v_nestloop text := current_setting('enable_nestloop');
BEGIN
  -- One index look-up per business, then one update by list. Written as joins, a 50,000 lead order took minutes: the rows are new, so the planner has no counts for them.
  SELECT min(x.seq), array_agg(x.source_id ORDER BY x.sold[1], x.sold[2] NULLS FIRST, x.seq, x.source_id) INTO v_first, v_ids FROM (
    SELECT i.source_id, i.seq,
           (SELECT ARRAY[count(DISTINCT a.tenant_id), extract(epoch FROM max(COALESCE(a.delivered_at, a.created_at)))::bigint] FROM lead_assignments a
             WHERE a.status NOT IN ('rejected', 'expired')
               AND a.lead_id = ANY (ARRAY(SELECT g.id FROM leads_global g WHERE g.fingerprint = i.lead->>'fingerprint')
                                 || ARRAY(SELECT g.id FROM leads_global g WHERE g.phone_normalized = i.lead->>'phone_normalized'))) AS sold
      FROM bulk_order_items i WHERE i.order_id = p_order_id AND i.state = 'waiting') x;
  PERFORM set_config('enable_nestloop', 'off', true);
  -- A business already listed from the bank is not listed again when a source returns it.
  DELETE FROM bulk_order_items i WHERE i.order_id = p_order_id AND i.state = 'waiting' AND i.source_id NOT LIKE 'bank:%'
     AND i.lead->>'fingerprint' IN (SELECT k.lead->>'fingerprint' FROM bulk_order_items k WHERE k.order_id = p_order_id AND k.source_id LIKE 'bank:%');
  UPDATE bulk_order_items b SET seq = v_first + r.place::int - 1
    FROM unnest(v_ids) WITH ORDINALITY AS r(source_id, place)
   WHERE b.order_id = p_order_id AND b.source_id = r.source_id AND b.seq <> v_first + r.place::int - 1;
  GET DIAGNOSTICS v_count = ROW_COUNT;
  PERFORM set_config('enable_nestloop', v_nestloop, true);
  RETURN v_count;
END $$;

-- Same function as before, with the reuse rules, the seller category and no merge by phone alone.
CREATE OR REPLACE FUNCTION public.leadx_bulk_deliver(p_order_id uuid, p_limit integer DEFAULT 500)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public SET jit = off AS $$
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

  -- Bulk orders use the list quota. Same lock order as every other quota function: customer row, then usage row.
  PERFORM 1 FROM tenants WHERE id = o.tenant_id FOR UPDATE;
  INSERT INTO usage_log (tenant_id, period) VALUES (o.tenant_id, v_period) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT leadx_quota_limit(o.tenant_id, 'list') + list_extra - list_delivered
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
                  AND ((q.phone = p.phone AND leadx_same_business(q.lead->>'name', q.lead->>'address', p.lead->>'name', p.lead->>'address')) OR q.fp = p.fp OR (q.domain = p.domain AND q.city IS NOT DISTINCT FROM p.city)))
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
  UPDATE _part p SET lead_id = g.id FROM leads_global g WHERE p.state IS NULL AND p.lead_id IS NULL AND g.phone_normalized = p.phone
     AND leadx_same_business(g.name, g.address, p.lead->>'name', p.lead->>'address');
  INSERT INTO leads_global (fingerprint, phone_normalized, phone_e164, name, name_normalized, address, city, state, website, website_domain,
                            category, email, email_status, source, source_url, raw_data, source_provenance)
  SELECT p.fp, CASE WHEN NOT EXISTS (SELECT 1 FROM leads_global x WHERE x.phone_normalized = p.phone)
              AND NOT EXISTS (SELECT 1 FROM _part q WHERE q.state IS NULL AND q.lead_id IS NULL AND q.phone = p.phone AND q.seq < p.seq) THEN p.phone END, p.e164, p.lead->>'name', lower(p.lead->>'name'), p.lead->>'address', p.lead->>'city', p.lead->>'state',
         p.lead->>'website', p.lead->>'website_domain', p.lead->>'category',
         p.email, CASE WHEN p.email IS NOT NULL THEN 'unknown' END,
         p.lead->>'source', p.lead->>'source_url', COALESCE(p.lead->'raw_data', '{}'::jsonb) || jsonb_strip_nulls(jsonb_build_object('phone_normalized', p.phone)),
         jsonb_build_object(p.lead->>'source', jsonb_build_object('url', p.lead->>'source_url', 'first_seen_at', now()))
    FROM _part p WHERE p.state IS NULL AND p.lead_id IS NULL ORDER BY p.fp
  ON CONFLICT DO NOTHING;
  UPDATE _part p SET lead_id = g.id FROM leads_global g WHERE p.state IS NULL AND p.lead_id IS NULL AND g.fingerprint = p.fp;
  UPDATE _part p SET lead_id = g.id FROM leads_global g WHERE p.state IS NULL AND p.lead_id IS NULL AND g.phone_normalized = p.phone
     AND leadx_same_business(g.name, g.address, p.lead->>'name', p.lead->>'address');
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
  -- Reuse rules. Row locks, taken in one order, so two parts cannot block each other; the check after them sees every finished sale.
  PERFORM 1 FROM leads_global WHERE id IN (SELECT lead_id FROM _part WHERE state IS NULL AND lead_id IS NOT NULL) ORDER BY id FOR NO KEY UPDATE;
  UPDATE _part p SET state = 'rejected', reason = r.reason
    FROM leadx_reuse_reasons((SELECT array_agg(lead_id) FROM _part WHERE state IS NULL), o.tenant_id, o.offer_category) r
   WHERE p.state IS NULL AND r.lead_id = p.lead_id AND r.reason IS NOT NULL;
  UPDATE _part SET state = 'rejected', reason = 'could_not_save' WHERE state IS NULL AND lead_id IS NULL;

  WITH pick AS (SELECT * FROM _part WHERE state IS NULL ORDER BY seq LIMIT v_room),
  ins AS (
    INSERT INTO lead_assignments (lead_id, tenant_id, vertical, offer_category, geo_tags, tier, delivered_at, delivery_channel, delivery_status,
                                  status, stage_id, stage_slug, crm_status, assignment_idempotency_key)
    SELECT p.lead_id, o.tenant_id, o.vertical, o.offer_category, array_remove(ARRAY[p.lead->>'city', p.lead->>'state', o.country], NULL),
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
  UPDATE usage_log SET list_delivered = list_delivered + v_new,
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

REVOKE ALL ON FUNCTION public.leadx_norm_offer(text), public.leadx_same_business(text, text, text, text), public.leadx_order_offer(), public.leadx_reuse_reasons(uuid[], uuid, text),
  public.leadx_lead_reuse_ok(uuid, uuid, text), public.leadx_assignment_reuse(), public.leadx_bulk_tidy(uuid), public.leadx_bulk_from_bank(uuid, integer),
  public.leadx_rank_order(uuid), public.leadx_bulk_deliver(uuid, integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_norm_offer(text), public.leadx_same_business(text, text, text, text), public.leadx_order_offer(), public.leadx_reuse_reasons(uuid[], uuid, text),
  public.leadx_lead_reuse_ok(uuid, uuid, text), public.leadx_assignment_reuse(), public.leadx_bulk_tidy(uuid), public.leadx_bulk_from_bank(uuid, integer),
  public.leadx_rank_order(uuid), public.leadx_bulk_deliver(uuid, integer) TO service_role;

NOTIFY pgrst, 'reload schema';
