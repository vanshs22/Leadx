-- Three price levels: list (Direct), verified (Enriched) and proven (Proven) leads, each with its own monthly quota. Additive: no table, column or row is removed.
--   proven leads: tenants.proven_leads_per_month_limit with usage_log.proven_delivered, proven_reserved, proven_extra (packs and credits), proven_carried
-- NULL in proven_leads_per_month_limit means "what the plan gives", so a plan change needs no extra write.

-- Give up instead of making the live site wait behind this migration; it can be run again. The first part takes short locks and commits;
-- the existing rows are checked after that, while the site reads and writes as usual.
SET lock_timeout = '5s';
BEGIN;

ALTER TABLE public.tenants ADD COLUMN IF NOT EXISTS proven_leads_per_month_limit integer;
-- The first month whose unused proven leads carry over: the month after this migration for workspaces that exist now, the month of the sign-up for new ones.
ALTER TABLE public.tenants ADD COLUMN IF NOT EXISTS proven_since date NOT NULL DEFAULT (date_trunc('month', now()) + interval '1 month')::date;
ALTER TABLE public.tenants ALTER COLUMN proven_since SET DEFAULT date_trunc('month', now())::date;
ALTER TABLE public.usage_log
  ADD COLUMN IF NOT EXISTS proven_delivered integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS proven_reserved integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS proven_extra integer NOT NULL DEFAULT 0,       -- does not end with the month
  ADD COLUMN IF NOT EXISTS proven_extra_used integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS proven_carried integer NOT NULL DEFAULT 0;     -- last month's unused plan leads; ends with this month
ALTER TABLE public.quota_reservations ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'verified';
ALTER TABLE public.lead_assignments ADD COLUMN IF NOT EXISTS quota_kind text;  -- NULL: verified (or a list order)
ALTER TABLE public.bulk_orders ADD COLUMN IF NOT EXISTS opened_within_days integer;
-- Plan leads that were already used above the limit when the pack was bought. The pack's counters include them, but they are not the pack's leads.
ALTER TABLE public.lead_pack_purchases ADD COLUMN IF NOT EXISTS over_limit integer NOT NULL DEFAULT 0;

-- true or NULL: a verified lead of this audience must prove a need, and uses the proven quota. Every audience made before this column existed
-- keeps using the verified quota. The default fills only a new column, so running this again changes no choice of a customer.
ALTER TABLE public.icp_profiles ADD COLUMN IF NOT EXISTS require_need boolean DEFAULT false;
ALTER TABLE public.icp_profiles ALTER COLUMN require_need DROP DEFAULT;

-- The new plan and the new kind of pack.
ALTER TABLE public.tenants DROP CONSTRAINT IF EXISTS tenants_plan_check_15_4;
ALTER TABLE public.tenants ADD CONSTRAINT tenants_plan_check_15_4 CHECK (plan IN ('free','starter','growth','proven','agency','managed')) NOT VALID;
ALTER TABLE public.tenants DROP CONSTRAINT IF EXISTS tenants_pending_plan_check_15_5;
ALTER TABLE public.tenants ADD CONSTRAINT tenants_pending_plan_check_15_5
  CHECK (pending_plan IS NULL OR pending_plan IN ('free','starter','growth','proven','agency','managed')) NOT VALID;
ALTER TABLE public.crypto_payments DROP CONSTRAINT IF EXISTS crypto_payments_plan_check;
ALTER TABLE public.crypto_payments ADD CONSTRAINT crypto_payments_plan_check CHECK (plan IN ('starter', 'growth', 'proven', 'agency', 'managed')) NOT VALID;
ALTER TABLE public.crypto_payments DROP CONSTRAINT IF EXISTS crypto_payments_pack_kind_check;
ALTER TABLE public.crypto_payments ADD CONSTRAINT crypto_payments_pack_kind_check CHECK (pack_kind IN ('list', 'verified', 'proven')) NOT VALID;
ALTER TABLE public.lead_pack_purchases DROP CONSTRAINT IF EXISTS lead_pack_purchases_kind_check;
ALTER TABLE public.lead_pack_purchases ADD CONSTRAINT lead_pack_purchases_kind_check CHECK (kind IN ('list', 'verified', 'proven')) NOT VALID;
ALTER TABLE public.tenants DROP CONSTRAINT IF EXISTS tenants_proven_leads_per_month_limit_check;
ALTER TABLE public.tenants ADD CONSTRAINT tenants_proven_leads_per_month_limit_check CHECK (proven_leads_per_month_limit >= 0) NOT VALID;
ALTER TABLE public.quota_reservations DROP CONSTRAINT IF EXISTS quota_reservations_kind_check;
ALTER TABLE public.quota_reservations ADD CONSTRAINT quota_reservations_kind_check CHECK (kind IN ('verified', 'proven')) NOT VALID;
ALTER TABLE public.lead_assignments DROP CONSTRAINT IF EXISTS lead_assignments_quota_kind_check;
ALTER TABLE public.lead_assignments ADD CONSTRAINT lead_assignments_quota_kind_check CHECK (quota_kind IN ('verified', 'proven')) NOT VALID;
ALTER TABLE public.bulk_orders DROP CONSTRAINT IF EXISTS bulk_orders_opened_within_days_check;
ALTER TABLE public.bulk_orders ADD CONSTRAINT bulk_orders_opened_within_days_check CHECK (opened_within_days > 0) NOT VALID;

-- The same numbers as app/core/plans.py; tests/test_three_levels.py compares them.
CREATE OR REPLACE FUNCTION public.leadx_plan_proven(p_plan text)
RETURNS integer LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE p_plan WHEN 'free' THEN 3 WHEN 'starter' THEN 3 WHEN 'growth' THEN 10 WHEN 'proven' THEN 400 WHEN 'agency' THEN 1500 WHEN 'managed' THEN 400 ELSE 0 END
$$;

-- One customer's own monthly number, before anything is shared with clients. A client of an agency has only what it was given.
CREATE OR REPLACE FUNCTION public.leadx_own_limit(t public.tenants, p_kind text)
RETURNS integer LANGUAGE sql STABLE SET search_path = public AS $$
  SELECT COALESCE(CASE p_kind WHEN 'list' THEN COALESCE(t.list_leads_per_month_limit, t.leads_per_month_limit)
                              WHEN 'proven' THEN COALESCE(t.proven_leads_per_month_limit, CASE WHEN leadx_in_agency_pool(t) THEN 0 ELSE leadx_plan_proven(t.plan) END)
                              ELSE t.leads_per_month_limit END, 0)
$$;

CREATE OR REPLACE FUNCTION public.leadx_quota_limit(p_tenant_id uuid, p_kind text DEFAULT 'verified', p_without_client uuid DEFAULT NULL)
RETURNS integer LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = public AS $$
DECLARE
  t tenants%ROWTYPE; v_own bigint; v_pool bigint; v_given bigint; p date := date_trunc('month', now())::date;
BEGIN
  SELECT * INTO t FROM tenants WHERE id = p_tenant_id;
  IF NOT FOUND THEN RETURN 0; END IF;
  v_own := leadx_own_limit(t, p_kind);
  IF leadx_in_agency_pool(t) THEN
    SELECT leadx_own_limit(a, p_kind) INTO v_pool FROM tenants a WHERE a.id = t.parent_tenant_id;
    SELECT COALESCE(sum(leadx_own_limit(c, p_kind)), 0) INTO v_given FROM tenants c WHERE c.parent_tenant_id = t.parent_tenant_id AND leadx_in_agency_pool(c);
    IF v_given > v_pool THEN v_own := v_own * v_pool / v_given; END IF;
    RETURN v_own;
  END IF;
  SELECT COALESCE(sum(GREATEST(leadx_own_limit(c, p_kind),
           -- Leads from the client's own packs and credits are not the agency's.
           -- shortcut: a plan lead given back after such a pack stays charged until the month ends; count it apart if an agency reports it.
           COALESCE(CASE p_kind WHEN 'list' THEN u.list_delivered - u.list_extra_used
                                WHEN 'proven' THEN u.proven_delivered + u.proven_reserved - u.proven_carried - u.proven_extra_used
                                ELSE u.leads_delivered + u.quota_reserved - u.verified_extra_used END
                    + (SELECT COALESCE(sum(k.over_limit), 0) FROM lead_pack_purchases k WHERE k.tenant_id = c.id AND k.kind = p_kind AND k.created_at >= p), 0))), 0)
    INTO v_given
    FROM tenants c LEFT JOIN usage_log u ON u.tenant_id = c.id AND u.period = p
   WHERE c.parent_tenant_id = p_tenant_id AND leadx_in_agency_pool(c) AND c.id IS DISTINCT FROM p_without_client;
  RETURN v_own - v_given;
END $$;

-- What is left of one quota in a usage row; negative when more was used than the limit allows now.
CREATE OR REPLACE FUNCTION public.leadx_quota_left(u public.usage_log, p_kind text)
RETURNS integer LANGUAGE sql STABLE SET search_path = public AS $$
  SELECT leadx_quota_limit(u.tenant_id, p_kind) + CASE p_kind
    WHEN 'list' THEN u.list_extra - u.list_delivered
    WHEN 'proven' THEN u.proven_extra + u.proven_carried - u.proven_delivered - u.proven_reserved
    ELSE COALESCE(u.rollover_credits, 0) - u.leads_delivered - u.quota_reserved END
$$;

-- What a new month starts with. Packs and credits stay until used. Plan leads that were not used carry over once: last month's own, never older ones.
-- A month without a usage row used nothing. leadx_plan_starts_month makes the row before a plan changes, so the limit read here is last month's.
CREATE OR REPLACE FUNCTION public.leadx_unused_proven(p_tenant_id uuid)
RETURNS TABLE (extra integer, carried integer) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT GREATEST(COALESCE(u.proven_extra - u.proven_extra_used, 0), 0),
         CASE WHEN t.proven_since >= date_trunc('month', now())::date THEN 0
              WHEN u.period = (date_trunc('month', now()) - interval '1 month')::date
                THEN LEAST(l.n, GREATEST(l.n + u.proven_carried + u.proven_extra_used - u.proven_delivered - u.proven_reserved, 0))
              ELSE l.n END
    FROM tenants t CROSS JOIN LATERAL (SELECT GREATEST(leadx_quota_limit(t.id, 'proven'), 0) AS n) l
    LEFT JOIN LATERAL (SELECT * FROM usage_log x WHERE x.tenant_id = t.id AND x.period < date_trunc('month', now())::date ORDER BY x.period DESC LIMIT 1) u ON true
   WHERE t.id = p_tenant_id
$$;

CREATE OR REPLACE FUNCTION public.leadx_plan_starts_month()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
BEGIN
  INSERT INTO usage_log (tenant_id, period) VALUES (OLD.id, date_trunc('month', now())::date) ON CONFLICT (tenant_id, period) DO NOTHING;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_plan_starts_month ON public.tenants;
CREATE TRIGGER trg_plan_starts_month BEFORE UPDATE ON public.tenants FOR EACH ROW
  WHEN (OLD.plan IS DISTINCT FROM NEW.plan OR OLD.proven_leads_per_month_limit IS DISTINCT FROM NEW.proven_leads_per_month_limit OR OLD.parent_tenant_id IS DISTINCT FROM NEW.parent_tenant_id)
  EXECUTE FUNCTION public.leadx_plan_starts_month();

CREATE OR REPLACE FUNCTION public.leadx_quota(p_tenant_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT jsonb_build_object(
    'verified', jsonb_build_object('limit', GREATEST(l.v, 0), 'extra', l.ve, 'used', l.vu, 'reserved', l.vr, 'left', GREATEST(l.v + l.ve - l.vu - l.vr, 0)),
    'list', jsonb_build_object('limit', GREATEST(l.b, 0), 'extra', l.be, 'used', l.bu, 'reserved', 0, 'left', GREATEST(l.b + l.be - l.bu, 0)),
    'proven', jsonb_build_object('limit', GREATEST(l.n, 0), 'extra', l.ne, 'used', l.nu, 'reserved', l.nr, 'left', GREATEST(l.n + l.ne - l.nu - l.nr, 0)))
  FROM (SELECT leadx_quota_limit(p_tenant_id, 'verified') AS v, leadx_quota_limit(p_tenant_id, 'list') AS b, leadx_quota_limit(p_tenant_id, 'proven') AS n,
               COALESCE(u.rollover_credits, c.verified, 0) AS ve, COALESCE(u.leads_delivered, 0) AS vu, COALESCE(u.quota_reserved, 0) AS vr,
               COALESCE(u.list_extra, c.list, 0) AS be, COALESCE(u.list_delivered, 0) AS bu,
               COALESCE(u.proven_extra + u.proven_carried, d.extra + d.carried, 0) AS ne, COALESCE(u.proven_delivered, 0) AS nu, COALESCE(u.proven_reserved, 0) AS nr
          FROM (SELECT 1) one
          LEFT JOIN usage_log u ON u.tenant_id = p_tenant_id AND u.period = date_trunc('month', now())::date
          LEFT JOIN leadx_unused_extra(p_tenant_id) c ON u.tenant_id IS NULL
          LEFT JOIN leadx_unused_proven(p_tenant_id) d ON u.tenant_id IS NULL) l
$$;

DROP FUNCTION IF EXISTS public.reserve_tenant_lead_slot(uuid, text);
CREATE OR REPLACE FUNCTION public.reserve_tenant_lead_slot(p_tenant_id uuid, p_tier text DEFAULT 'A', p_kind text DEFAULT 'verified')
RETURNS boolean LANGUAGE plpgsql SET search_path = public AS $$
DECLARE p date := date_trunc('month', now())::date; v_left int;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  IF NOT FOUND THEN RETURN false; END IF;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT leadx_quota_left(u, p_kind) INTO v_left FROM usage_log u WHERE tenant_id = p_tenant_id AND period = p FOR UPDATE;
  IF v_left <= 0 THEN RETURN false; END IF;
  UPDATE usage_log
     SET leads_delivered = leads_delivered + (p_kind <> 'proven')::int, proven_delivered = proven_delivered + (p_kind = 'proven')::int,
         tier_a_count = tier_a_count + (upper(COALESCE(p_tier, 'A')) = 'A')::int,
         tier_b_count = tier_b_count + (upper(COALESCE(p_tier, 'A')) = 'B')::int,
         tier_c_count = tier_c_count + (upper(COALESCE(p_tier, 'A')) = 'C')::int,
         updated_at = now()
   WHERE tenant_id = p_tenant_id AND period = p;
  RETURN true;
END $$;

DROP FUNCTION IF EXISTS public.release_tenant_lead_slot(uuid, text);
CREATE OR REPLACE FUNCTION public.release_tenant_lead_slot(p_tenant_id uuid, p_tier text DEFAULT 'A', p_kind text DEFAULT 'verified')
RETURNS void LANGUAGE sql SET search_path = public AS $$
  UPDATE usage_log
     SET leads_delivered = GREATEST(leads_delivered - (p_kind <> 'proven')::int, 0),
         proven_delivered = GREATEST(proven_delivered - (p_kind = 'proven')::int, 0),
         tier_a_count = GREATEST(tier_a_count - (upper(COALESCE(p_tier, 'A')) = 'A')::int, 0),
         tier_b_count = GREATEST(tier_b_count - (upper(COALESCE(p_tier, 'A')) = 'B')::int, 0),
         tier_c_count = GREATEST(tier_c_count - (upper(COALESCE(p_tier, 'A')) = 'C')::int, 0),
         updated_at = now()
   WHERE tenant_id = p_tenant_id AND period = date_trunc('month', now())::date
$$;

DROP FUNCTION IF EXISTS public.leadx_reserve_discovery_quota(uuid, uuid, uuid, integer, text);
CREATE OR REPLACE FUNCTION public.leadx_reserve_discovery_quota(
  p_reservation_id uuid, p_tenant_id uuid, p_request_id uuid, p_requested integer, p_settlement_key text,
  p_kind text DEFAULT 'verified'
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE p date := date_trunc('month', now())::date; v_left integer; v_existing quota_reservations%ROWTYPE;
BEGIN
  IF p_reservation_id IS NULL OR p_tenant_id IS NULL OR p_request_id IS NULL
     OR p_requested IS NULL OR p_requested <= 0 OR p_kind IS NULL OR p_kind NOT IN ('verified', 'proven') OR NULLIF(btrim(COALESCE(p_settlement_key, '')), '') IS NULL THEN
    RETURN jsonb_build_object('ok', false, 'reason', 'invalid_reservation');
  END IF;
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok', false, 'reason', 'tenant_not_found'); END IF;
  SELECT * INTO v_existing FROM quota_reservations WHERE tenant_id = p_tenant_id AND settlement_key = p_settlement_key FOR UPDATE;
  IF FOUND THEN
    RETURN jsonb_build_object('ok', true, 'replayed', true, 'reservation_id', v_existing.id, 'granted', v_existing.reserved_quantity, 'status', v_existing.status);
  END IF;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT GREATEST(leadx_quota_left(u, p_kind), 0) INTO v_left FROM usage_log u WHERE tenant_id = p_tenant_id AND period = p FOR UPDATE;
  IF v_left < p_requested THEN RETURN jsonb_build_object('ok', false, 'reason', 'quota_exhausted', 'granted', v_left, 'kind', p_kind); END IF;
  INSERT INTO quota_reservations (id, tenant_id, request_id, requested_quantity, reserved_quantity, settlement_key, kind)
  VALUES (p_reservation_id, p_tenant_id, p_request_id, p_requested, p_requested, p_settlement_key, p_kind);
  UPDATE usage_log SET quota_reserved = quota_reserved + CASE p_kind WHEN 'proven' THEN 0 ELSE p_requested END,
         proven_reserved = proven_reserved + CASE p_kind WHEN 'proven' THEN p_requested ELSE 0 END, updated_at = now() WHERE tenant_id = p_tenant_id AND period = p;
  RETURN jsonb_build_object('ok', true, 'replayed', false, 'reservation_id', p_reservation_id, 'granted', p_requested);
END $$;

CREATE OR REPLACE FUNCTION public.consume_tenant_discovery_slot(p_tenant_id uuid, p_request_id uuid, p_tier text DEFAULT 'A')
RETURNS boolean LANGUAGE plpgsql SET search_path = public AS $$
DECLARE d discovery_requests%ROWTYPE; r quota_reservations%ROWTYPE;
BEGIN
  SELECT * INTO d FROM discovery_requests WHERE id = p_request_id AND tenant_id = p_tenant_id FOR UPDATE;
  IF NOT FOUND OR COALESCE(d.approved_leads, 0) <= COALESCE(d.assigned_count, 0) THEN RETURN false; END IF;
  IF d.reservation_id IS NOT NULL THEN
    SELECT * INTO r FROM quota_reservations WHERE id = d.reservation_id FOR UPDATE;
    IF r.status <> 'reserved' THEN RETURN false; END IF;  -- withdrawn or already settled: a late worker gets nothing
  END IF;
  UPDATE discovery_requests SET assigned_count = COALESCE(assigned_count, 0) + 1, updated_at = now() WHERE id = p_request_id;
  UPDATE usage_log
     SET quota_reserved = GREATEST(quota_reserved - (COALESCE(r.kind, 'verified') <> 'proven')::int, 0),
         leads_delivered = leads_delivered + (COALESCE(r.kind, 'verified') <> 'proven')::int,
         proven_reserved = GREATEST(proven_reserved - (COALESCE(r.kind, 'verified') = 'proven')::int, 0),
         proven_delivered = proven_delivered + (COALESCE(r.kind, 'verified') = 'proven')::int,
         tier_a_count = tier_a_count + (upper(COALESCE(p_tier, 'A')) = 'A')::int,
         tier_b_count = tier_b_count + (upper(COALESCE(p_tier, 'A')) = 'B')::int,
         tier_c_count = tier_c_count + (upper(COALESCE(p_tier, 'A')) = 'C')::int, updated_at = now()
   WHERE tenant_id = p_tenant_id AND period = date_trunc('month', COALESCE(r.created_at, now()))::date;
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.release_tenant_discovery_slot(p_tenant_id uuid, p_request_id uuid)
RETURNS void LANGUAGE plpgsql SET search_path = public AS $$
DECLARE d discovery_requests%ROWTYPE; r quota_reservations%ROWTYPE;
BEGIN
  SELECT * INTO d FROM discovery_requests WHERE id = p_request_id AND tenant_id = p_tenant_id FOR UPDATE;
  IF NOT FOUND OR COALESCE(d.assigned_count, 0) <= 0 THEN RETURN; END IF;
  SELECT * INTO r FROM quota_reservations WHERE id = d.reservation_id FOR UPDATE;
  UPDATE discovery_requests SET assigned_count = assigned_count - 1, updated_at = now() WHERE id = p_request_id;
  IF r.kind = 'proven' THEN
    UPDATE usage_log SET proven_delivered = GREATEST(proven_delivered - 1, 0), proven_reserved = proven_reserved + (r.status = 'reserved')::int, updated_at = now()
     WHERE tenant_id = p_tenant_id AND period = date_trunc('month', r.created_at)::date;
    RETURN;
  END IF;
  UPDATE usage_log SET leads_delivered = GREATEST(leads_delivered - 1, 0),
         quota_reserved = quota_reserved + (COALESCE(r.status, 'reserved') = 'reserved')::int, updated_at = now()
   WHERE tenant_id = p_tenant_id AND period = date_trunc('month', COALESCE(r.created_at, now()))::date;
END $$;

CREATE OR REPLACE FUNCTION public.leadx_settle_discovery_reservation(
  p_reservation_id uuid, p_tenant_id uuid, p_settlement_key text, p_committed integer DEFAULT 0, p_released integer DEFAULT 0
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE r quota_reservations%ROWTYPE; v_used integer; v_free integer; v_status text;
BEGIN
  IF p_committed < 0 OR p_released < 0 OR NULLIF(btrim(COALESCE(p_settlement_key, '')), '') IS NULL THEN
    RETURN jsonb_build_object('ok', false, 'reason', 'invalid_settlement');
  END IF;
  SELECT * INTO r FROM quota_reservations WHERE id = p_reservation_id AND tenant_id = p_tenant_id FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok', false, 'reason', 'reservation_not_found'); END IF;
  IF r.status <> 'reserved' THEN
    RETURN jsonb_build_object('ok', true, 'replayed', true, 'status', r.status, 'committed', r.committed_quantity, 'released', r.released_quantity);
  END IF;
  -- Leads already assigned are the truth, not the caller's number: they were counted one by one.
  SELECT LEAST(COALESCE(assigned_count, 0), r.reserved_quantity) INTO v_used FROM discovery_requests WHERE id = r.request_id AND tenant_id = p_tenant_id;
  v_free := r.reserved_quantity - COALESCE(v_used, LEAST(p_committed, r.reserved_quantity));
  v_status := CASE WHEN v_free < r.reserved_quantity THEN 'committed' ELSE 'released' END;
  INSERT INTO quota_settlements (reservation_id, tenant_id, settlement_key, outcome, quantity, committed_quantity, released_quantity)
  VALUES (r.id, r.tenant_id, p_settlement_key, v_status, r.reserved_quantity - v_free, r.reserved_quantity - v_free, v_free)
  ON CONFLICT (reservation_id, settlement_key) DO NOTHING;
  UPDATE quota_reservations SET status = v_status, committed_quantity = r.reserved_quantity - v_free, released_quantity = v_free, updated_at = now() WHERE id = r.id;
  IF r.kind = 'proven' THEN
    UPDATE usage_log SET proven_reserved = GREATEST(proven_reserved - CASE WHEN v_used IS NULL THEN r.reserved_quantity ELSE v_free END, 0),
           proven_delivered = proven_delivered + CASE WHEN v_used IS NULL THEN r.reserved_quantity - v_free ELSE 0 END, updated_at = now()
     WHERE tenant_id = p_tenant_id AND period = date_trunc('month', r.created_at)::date;
  ELSE
  UPDATE usage_log SET quota_reserved = GREATEST(quota_reserved - CASE WHEN v_used IS NULL THEN r.reserved_quantity ELSE v_free END, 0),
         leads_delivered = leads_delivered + CASE WHEN v_used IS NULL THEN r.reserved_quantity - v_free ELSE 0 END, updated_at = now()
   WHERE tenant_id = p_tenant_id AND period = date_trunc('month', r.created_at)::date;
  END IF;
  RETURN jsonb_build_object('ok', true, 'replayed', false, 'status', v_status,
    'committed', r.reserved_quantity - v_free, 'released', v_free, 'settlement_key', p_settlement_key);
END $$;

DROP FUNCTION IF EXISTS public.leadx_set_client_quota(uuid, uuid, integer, integer);
CREATE OR REPLACE FUNCTION public.leadx_set_client_quota(p_parent uuid, p_client uuid, p_verified integer, p_list integer DEFAULT NULL, p_proven integer DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE c tenants%ROWTYPE; u usage_log%ROWTYPE; v_free_v bigint; v_free_l bigint; v_list integer; v_proven integer; v_free_p bigint; p date := date_trunc('month', now())::date;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_parent FOR UPDATE;
  SELECT * INTO c FROM tenants WHERE id = p_client AND parent_tenant_id = p_parent FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok', false, 'reason', 'client_not_found'); END IF;
  IF NOT leadx_in_agency_pool(c) THEN RETURN jsonb_build_object('ok', false, 'reason', 'client_pays_itself'); END IF;
  IF p_verified IS NULL OR p_verified < 0 OR p_list < 0 OR p_proven < 0 THEN RETURN jsonb_build_object('ok', false, 'reason', 'invalid_quota'); END IF;
  -- What is carried over is worked out from the shares as they were at the end of last month, so before they change.
  INSERT INTO usage_log (tenant_id, period) VALUES (p_parent, p), (p_client, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT * INTO u FROM usage_log WHERE tenant_id = p_parent AND period = p;
  v_list := COALESCE(p_list, c.list_leads_per_month_limit, c.leads_per_month_limit, 0);
  v_proven := COALESCE(p_proven, leadx_own_limit(c, 'proven'));
  v_free_p := GREATEST(leadx_quota_limit(p_parent, 'proven', p_client)
              - GREATEST(u.proven_delivered + u.proven_reserved - u.proven_extra - u.proven_carried, 0), 0);
  -- Top-ups stay with the agency: only plan quota can be handed out, and only what the agency has not used itself.
  v_free_v := GREATEST(leadx_quota_limit(p_parent, 'verified', p_client)
              - GREATEST(COALESCE(u.leads_delivered, 0) + COALESCE(u.quota_reserved, 0) - COALESCE(u.rollover_credits, 0), 0), 0);
  v_free_l := GREATEST(leadx_quota_limit(p_parent, 'list', p_client)
              - GREATEST(COALESCE(u.list_delivered, 0) - COALESCE(u.list_extra, 0), 0), 0);
  IF p_verified > v_free_v AND p_verified > c.leads_per_month_limit THEN
    RETURN jsonb_build_object('ok', false, 'reason', 'quota_exceeds_available', 'kind', 'verified', 'free', v_free_v);
  END IF;
  IF v_list > v_free_l AND v_list > COALESCE(c.list_leads_per_month_limit, c.leads_per_month_limit, 0) THEN
    RETURN jsonb_build_object('ok', false, 'reason', 'quota_exceeds_available', 'kind', 'list', 'free', v_free_l);
  END IF;
  IF v_proven > v_free_p AND v_proven > leadx_own_limit(c, 'proven') THEN
    RETURN jsonb_build_object('ok', false, 'reason', 'quota_exceeds_available', 'kind', 'proven', 'free', v_free_p);
  END IF;
  UPDATE tenants SET leads_per_month_limit = p_verified, list_leads_per_month_limit = v_list, proven_leads_per_month_limit = v_proven WHERE id = p_client;
  RETURN jsonb_build_object('ok', true, 'verified', p_verified, 'list', v_list, 'proven', v_proven, 'unallocated_proven', GREATEST(v_free_p - v_proven, 0),
    'unallocated', GREATEST(v_free_v - p_verified, 0), 'unallocated_list', GREATEST(v_free_l - v_list, 0));
END $$;

CREATE OR REPLACE FUNCTION public.leadx_credit_lead(p_tenant_id uuid, p_assignment_id uuid, p_type text, p_detail jsonb DEFAULT '{}', p_by_client boolean DEFAULT false)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE a lead_assignments%ROWTYPE; u usage_log%ROWTYPE; v_kind text; v_given integer; v_batch integer := 0; p date := date_trunc('month', now())::date;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  SELECT * INTO a FROM lead_assignments WHERE id = p_assignment_id AND tenant_id = p_tenant_id;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok', false, 'error', 'assignment_not_found'); END IF;
  IF EXISTS (SELECT 1 FROM lead_credits WHERE assignment_id = p_assignment_id) THEN
    RETURN jsonb_build_object('ok', true, 'already_credited', true);
  END IF;
  v_kind := CASE WHEN a.assignment_idempotency_key LIKE 'bulk:%' THEN 'list' ELSE COALESCE(a.quota_kind, 'verified') END;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT * INTO u FROM usage_log WHERE tenant_id = p_tenant_id AND period = p FOR UPDATE;
  IF p_by_client THEN
    IF a.delivered_at IS NULL OR a.delivered_at < now() - interval '14 days' THEN
      RETURN jsonb_build_object('ok', false, 'credited', 0, 'error', 'too_old');
    END IF;
    SELECT count(*) INTO v_given FROM lead_credits
     WHERE tenant_id = p_tenant_id AND period = p AND detail->>'source' = 'client_report' AND COALESCE(detail->>'kind', 'verified') = v_kind;
    IF v_given >= GREATEST(5, ceil(0.2 * (v_given + CASE v_kind WHEN 'list' THEN u.list_delivered WHEN 'proven' THEN u.proven_delivered ELSE u.leads_delivered END))) THEN
      RETURN jsonb_build_object('ok', false, 'credited', 0, 'error', 'monthly_cap');
    END IF;
  END IF;
  INSERT INTO lead_credits (tenant_id, assignment_id, lead_id, credit_type, amount, period, detail)
  VALUES (p_tenant_id, p_assignment_id, a.lead_id, p_type, 1, p, COALESCE(p_detail, '{}'::jsonb) || jsonb_build_object('kind', v_kind));
  -- A lead from last month cannot lower this month's count below zero, so it becomes one extra lead instead.
  IF v_kind = 'list' THEN
    UPDATE usage_log SET list_delivered = GREATEST(list_delivered - 1, 0), list_extra = list_extra + (list_delivered = 0)::int,
           leads_credited = COALESCE(leads_credited, 0) + 1, updated_at = now() WHERE id = u.id;
  ELSIF v_kind = 'proven' THEN
    UPDATE usage_log SET proven_delivered = GREATEST(proven_delivered - 1, 0), proven_extra = proven_extra + (proven_delivered = 0)::int,
           leads_credited = COALESCE(leads_credited, 0) + 1, updated_at = now() WHERE id = u.id;
  ELSE
    UPDATE usage_log SET leads_delivered = GREATEST(leads_delivered - 1, 0), rollover_credits = COALESCE(rollover_credits, 0) + (leads_delivered = 0)::int,
           leads_credited = COALESCE(leads_credited, 0) + 1, updated_at = now() WHERE id = u.id;
  END IF;
  -- The 60-day hold of a proven lead ends with its refund. Paid exclusivity is icp_profiles.exclusivity and territories, not this.
  UPDATE lead_assignments SET exclusive_until = NULL WHERE id = p_assignment_id AND v_kind = 'proven' AND exclusive_until IS NOT NULL;
  IF p_detail->>'source' IS DISTINCT FROM 'batch' THEN v_batch := leadx_credit_batch(p_tenant_id, p_assignment_id); END IF;
  RETURN jsonb_build_object('ok', true, 'credited', 1, 'kind', v_kind, 'period', p, 'credit_type', p_type, 'lead_id', a.lead_id, 'batch_credited', v_batch);
END $$;

-- More than 10% of a finished request or run of 20 or more verified or proven leads was credited: credit the rest of it too. Returns how many.
-- A customer's own report counts only when we checked it (need_wrong): otherwise three claims would refund a whole batch.
-- Each lead is credited at most once, so a repeat adds nothing. The monthly cap is for single reports and does not stop this.
CREATE OR REPLACE FUNCTION public.leadx_credit_batch(p_tenant_id uuid, p_assignment_id uuid)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE a lead_assignments%ROWTYPE; v_run text; v_size integer; v_bad integer; v_open uuid[]; v_id uuid; v_done integer := 0;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  SELECT * INTO a FROM lead_assignments WHERE id = p_assignment_id AND tenant_id = p_tenant_id;
  v_run := substring(a.assignment_idempotency_key FROM '^([0-9a-f]{8}-[0-9a-f-]{27}):');  -- assign_lead writes run:lead
  IF a.discovery_request_id IS NULL AND v_run IS NULL THEN RETURN 0; END IF;
  -- Still delivering: the size is not known yet. The daily check asks again.
  IF EXISTS (SELECT 1 FROM quota_reservations WHERE request_id = a.discovery_request_id AND tenant_id = p_tenant_id AND status = 'reserved')
     OR EXISTS (SELECT 1 FROM pipeline_runs WHERE id::text = v_run AND status IN ('queued', 'running')) THEN RETURN 0; END IF;
  SELECT count(*), array_agg(b.id ORDER BY b.id) FILTER (WHERE NOT EXISTS (
           -- A business sold again after 90 days keeps its row; a credit for the earlier sale says nothing about this one.
           SELECT 1 FROM lead_credits c WHERE c.assignment_id = b.id AND c.created_at >= COALESCE(b.delivered_at, b.created_at))),
         count(*) FILTER (WHERE EXISTS (
           SELECT 1 FROM lead_credits c WHERE c.assignment_id = b.id AND c.created_at >= COALESCE(b.delivered_at, b.created_at)
              AND (c.detail->>'source' IS DISTINCT FROM 'client_report' OR c.detail->>'need_wrong' = 'true')))
    INTO v_size, v_open, v_bad FROM lead_assignments b
   WHERE b.tenant_id = p_tenant_id AND COALESCE(b.assignment_idempotency_key, '') NOT LIKE 'bulk:%'
     AND CASE WHEN a.discovery_request_id IS NOT NULL THEN b.discovery_request_id = a.discovery_request_id
              ELSE b.discovery_request_id IS NULL AND b.assignment_idempotency_key LIKE v_run || ':%' END
     AND NOT (b.status = 'rejected' AND COALESCE(b.delivery_status, '') = 'failed');  -- not saved, so its quota was already given back
  IF v_size < 20 OR v_bad * 10 <= v_size THEN RETURN 0; END IF;
  FOREACH v_id IN ARRAY COALESCE(v_open, '{}') LOOP
    v_done := v_done + COALESCE((leadx_credit_lead(p_tenant_id, v_id, 'manual', jsonb_build_object('source', 'batch', 'from', p_assignment_id))->>'credited')::int, 0);
  END LOOP;
  RETURN v_done;
END $$;

CREATE OR REPLACE FUNCTION public.leadx_usage_extra()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE u record; v record;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.period = date_trunc('month', now())::date THEN
      SELECT * INTO u FROM leadx_unused_extra(NEW.tenant_id);
      NEW.rollover_credits := COALESCE(NEW.rollover_credits, 0) + COALESCE(u.verified, 0);
      NEW.list_extra := COALESCE(NEW.list_extra, 0) + COALESCE(u.list, 0);
      SELECT * INTO v FROM leadx_unused_proven(NEW.tenant_id);
      NEW.proven_extra := NEW.proven_extra + COALESCE(v.extra, 0);
      NEW.proven_carried := COALESCE(v.carried, 0);
    END IF;
  ELSE
    IF NEW.leads_delivered + NEW.quota_reserved <> OLD.leads_delivered + OLD.quota_reserved THEN
      NEW.verified_extra_used := leadx_extra_used(NEW.verified_extra_used, OLD.leads_delivered + OLD.quota_reserved, NEW.leads_delivered + NEW.quota_reserved, leadx_quota_limit(NEW.tenant_id, 'verified'));
    END IF;
    IF NEW.proven_delivered + NEW.proven_reserved <> OLD.proven_delivered + OLD.proven_reserved THEN
      NEW.proven_extra_used := leadx_extra_used(NEW.proven_extra_used, OLD.proven_delivered + OLD.proven_reserved, NEW.proven_delivered + NEW.proven_reserved,
        GREATEST(leadx_quota_limit(NEW.tenant_id, 'proven'), 0) + NEW.proven_carried);
    END IF;
    IF NEW.list_delivered <> OLD.list_delivered THEN
      NEW.list_extra_used := leadx_extra_used(NEW.list_extra_used, OLD.list_delivered, NEW.list_delivered, leadx_quota_limit(NEW.tenant_id, 'list'));
    END IF;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_usage_extra_used ON public.usage_log;
CREATE TRIGGER trg_usage_extra_used BEFORE UPDATE ON public.usage_log FOR EACH ROW
  WHEN ((NEW.rollover_credits > 0 OR NEW.list_extra > 0 OR NEW.proven_extra > 0) AND NEW.period >= date_trunc('month', now())::date)
  EXECUTE FUNCTION public.leadx_usage_extra();

CREATE OR REPLACE FUNCTION public.leadx_add_lead_pack(p_tenant_id uuid, p_payment_ref text, p_kind text, p_leads integer, p_amount integer, p_currency text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE p date := date_trunc('month', now())::date; v_over integer;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'tenant_not_found'; END IF;
  INSERT INTO lead_pack_purchases (payment_ref, tenant_id, kind, leads, amount, currency)
  VALUES (p_payment_ref, p_tenant_id, p_kind, p_leads, p_amount, p_currency) ON CONFLICT (payment_ref) DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  UPDATE billing_checkouts SET state = 'paid' WHERE payment_ref = p_payment_ref;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  -- After a move to a smaller plan the month can already be over its limit. The pack must still give all its leads.
  SELECT GREATEST(CASE p_kind WHEN 'list' THEN list_delivered - list_extra WHEN 'proven' THEN proven_delivered + proven_reserved - proven_extra - proven_carried
                              ELSE leads_delivered + quota_reserved - rollover_credits END - leadx_quota_limit(p_tenant_id, p_kind), 0)
    INTO v_over FROM usage_log WHERE tenant_id = p_tenant_id AND period = p FOR UPDATE;
  UPDATE lead_pack_purchases SET over_limit = v_over WHERE payment_ref = p_payment_ref;
  UPDATE usage_log
     SET rollover_credits = rollover_credits + CASE p_kind WHEN 'verified' THEN p_leads + v_over ELSE 0 END,
         verified_extra_used = verified_extra_used + CASE p_kind WHEN 'verified' THEN v_over ELSE 0 END,
         list_extra = list_extra + CASE p_kind WHEN 'list' THEN p_leads + v_over ELSE 0 END,
         list_extra_used = list_extra_used + CASE p_kind WHEN 'list' THEN v_over ELSE 0 END,
         proven_extra = proven_extra + CASE p_kind WHEN 'proven' THEN p_leads + v_over ELSE 0 END,
         proven_extra_used = proven_extra_used + CASE p_kind WHEN 'proven' THEN v_over ELSE 0 END, updated_at = now()
   WHERE tenant_id = p_tenant_id AND period = p;
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.leadx_apply_crypto_payment(p_payment_ref text, p_payment_id text, p_amount integer, p_currency text,
  p_verified_limit integer, p_list_limit integer, p_allow_tier_b boolean, p_catalog_version text, p_snapshot jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  o crypto_payments%ROWTYPE; t tenants%ROWTYPE; v_ranks text[] := ARRAY['free', 'starter', 'growth', 'proven', 'agency', 'managed'];
  v_running boolean; v_from timestamptz := now(); v_until timestamptz;
BEGIN
  SELECT * INTO o FROM crypto_payments WHERE payment_ref = p_payment_ref FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'crypto_payment_not_found'; END IF;
  IF p_amount IS DISTINCT FROM o.amount OR upper(p_currency) IS DISTINCT FROM upper(o.currency) THEN RETURN 'mismatch'; END IF;
  IF o.state = 'paid' AND o.payment_id = p_payment_id THEN RETURN 'duplicate'; END IF;
  IF o.state <> 'open' THEN RETURN 'refund'; END IF;  -- not wanted, or a second payment of the same page

  IF o.pack_kind IS NOT NULL THEN
    PERFORM leadx_add_lead_pack(o.tenant_id, 'crypto_' || o.payment_ref, o.pack_kind, o.pack_leads, o.amount, o.currency);
  ELSE
    SELECT * INTO t FROM tenants WHERE id = o.tenant_id FOR UPDATE;
    v_running := t.plan <> 'free' AND t.crypto_paid_until IS NOT NULL AND t.crypto_paid_until > now();
    IF (t.plan <> 'free' AND t.crypto_paid_until IS NULL AND t.billing_status IN ('active', 'trialing', 'past_due', 'paused')
          AND COALESCE(t.stripe_subscription_id, t.razorpay_subscription_id) IS NOT NULL)
       OR (v_running AND array_position(v_ranks, o.plan) < array_position(v_ranks, t.plan)) THEN
      UPDATE crypto_payments SET state = 'refund', payment_id = p_payment_id, paid_at = now() WHERE payment_ref = p_payment_ref;
      RETURN 'refund';
    END IF;
    IF v_running AND o.plan = t.plan THEN v_from := t.crypto_paid_until; END IF;  -- paid early: the new time is added to the end
    v_until := v_from + CASE o.billing_interval WHEN 'annual' THEN interval '1 year' ELSE interval '1 month' END;
    UPDATE tenants SET plan = o.plan, leads_per_month_limit = p_verified_limit, list_leads_per_month_limit = p_list_limit, proven_leads_per_month_limit = NULL, allow_tier_b = p_allow_tier_b,
           billing_status = 'active', billing_interval = o.billing_interval, billing_grace_until = NULL, billing_cancel_at_period_end = true,
           crypto_paid_until = v_until, stripe_current_period_start = now(), stripe_current_period_end = v_until,
           stripe_subscription_id = NULL, razorpay_subscription_id = NULL, payment_method_state = 'absent',
           pending_plan = NULL, pending_leads_per_month_limit = NULL, pending_list_leads_per_month_limit = NULL,
           billing_catalog_version = p_catalog_version, billing_plan_snapshot = p_snapshot
     WHERE id = o.tenant_id;
  END IF;
  UPDATE crypto_payments SET state = 'paid', payment_id = p_payment_id, paid_until = v_until, paid_at = now() WHERE payment_ref = p_payment_ref;
  RETURN 'applied';
END $$;

CREATE OR REPLACE FUNCTION public.leadx_bulk_receipt(p_order_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT jsonb_build_object(
    'found', count(i.source_id) + u.n, 'delivered', count(*) FILTER (WHERE state = 'delivered'), 'rejected', count(*) FILTER (WHERE state = 'rejected'),
    'already_yours', count(*) FILTER (WHERE state = 'already_yours'), 'waiting', count(*) FILTER (WHERE state = 'waiting') + u.n,
    'with_website', count(*) FILTER (WHERE state = 'delivered' AND lead->>'website' IS NOT NULL),
    'with_phone', count(*) FILTER (WHERE state = 'delivered' AND COALESCE(NULLIF(lead->>'phone_e164', ''), NULLIF(lead->>'phone_normalized', ''), NULLIF(e.phone_from_web, '')) IS NOT NULL),
    'with_email', count(*) FILTER (WHERE state = 'delivered' AND COALESCE(NULLIF(lead->>'email', ''), NULLIF(e.email, '')) IS NOT NULL),
    'with_owner', count(*) FILTER (WHERE state = 'delivered' AND COALESCE(NULLIF(lead->>'owner_name', ''), NULLIF(e.owner_name, '')) IS NOT NULL),
    'filled_in', count(*) FILTER (WHERE state = 'delivered' AND filled_at IS NOT NULL),
    'reasons', COALESCE((SELECT jsonb_object_agg(reason, n) FROM (SELECT reason, count(*) n FROM bulk_order_items
                          WHERE order_id = p_order_id AND state = 'rejected' GROUP BY reason) r), '{}'::jsonb))
  FROM (SELECT COALESCE((SELECT unused FROM bulk_orders WHERE id = p_order_id), 0) AS n) u
  LEFT JOIN bulk_order_items i ON i.order_id = p_order_id AND i.source_id IS NOT NULL
  LEFT JOIN enrichment e ON e.lead_id = i.lead_id  -- one row per business
  GROUP BY u.n
$$;

REVOKE ALL ON FUNCTION public.leadx_usage_extra(), public.leadx_plan_starts_month(),
  public.leadx_plan_proven(text),
  public.leadx_own_limit(public.tenants, text),
  public.leadx_quota_limit(uuid, text, uuid),
  public.leadx_quota_left(public.usage_log, text),
  public.leadx_unused_proven(uuid),
  public.leadx_quota(uuid),
  public.reserve_tenant_lead_slot(uuid, text, text),
  public.release_tenant_lead_slot(uuid, text, text),
  public.leadx_reserve_discovery_quota(uuid, uuid, uuid, integer, text, text),
  public.consume_tenant_discovery_slot(uuid, uuid, text),
  public.release_tenant_discovery_slot(uuid, uuid),
  public.leadx_settle_discovery_reservation(uuid, uuid, text, integer, integer),
  public.leadx_set_client_quota(uuid, uuid, integer, integer, integer),
  public.leadx_credit_lead(uuid, uuid, text, jsonb, boolean),
  public.leadx_credit_batch(uuid, uuid),
  public.leadx_add_lead_pack(uuid, text, text, integer, integer, text),
  public.leadx_apply_crypto_payment(text, text, integer, text, integer, integer, boolean, text, jsonb),
  public.leadx_bulk_receipt(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_plan_proven(text),
  public.leadx_own_limit(public.tenants, text),
  public.leadx_quota_limit(uuid, text, uuid),
  public.leadx_quota_left(public.usage_log, text),
  public.leadx_unused_proven(uuid),
  public.leadx_quota(uuid),
  public.reserve_tenant_lead_slot(uuid, text, text),
  public.release_tenant_lead_slot(uuid, text, text),
  public.leadx_reserve_discovery_quota(uuid, uuid, uuid, integer, text, text),
  public.consume_tenant_discovery_slot(uuid, uuid, text),
  public.release_tenant_discovery_slot(uuid, uuid),
  public.leadx_settle_discovery_reservation(uuid, uuid, text, integer, integer),
  public.leadx_set_client_quota(uuid, uuid, integer, integer, integer),
  public.leadx_credit_lead(uuid, uuid, text, jsonb, boolean),
  public.leadx_credit_batch(uuid, uuid),
  public.leadx_add_lead_pack(uuid, text, text, integer, integer, text),
  public.leadx_apply_crypto_payment(text, text, integer, text, integer, integer, boolean, text, jsonb),
  public.leadx_bulk_receipt(uuid) TO service_role;

COMMIT;

ALTER TABLE public.tenants VALIDATE CONSTRAINT tenants_plan_check_15_4;
ALTER TABLE public.tenants VALIDATE CONSTRAINT tenants_pending_plan_check_15_5;
ALTER TABLE public.crypto_payments VALIDATE CONSTRAINT crypto_payments_plan_check;
ALTER TABLE public.crypto_payments VALIDATE CONSTRAINT crypto_payments_pack_kind_check;
ALTER TABLE public.lead_pack_purchases VALIDATE CONSTRAINT lead_pack_purchases_kind_check;
ALTER TABLE public.tenants VALIDATE CONSTRAINT tenants_proven_leads_per_month_limit_check;
ALTER TABLE public.quota_reservations VALIDATE CONSTRAINT quota_reservations_kind_check;
ALTER TABLE public.lead_assignments VALIDATE CONSTRAINT lead_assignments_quota_kind_check;
ALTER TABLE public.bulk_orders VALIDATE CONSTRAINT bulk_orders_opened_within_days_check;
-- A Cal.com booking that is delivered twice at the same time is stored once.
CREATE UNIQUE INDEX IF NOT EXISTS uq_lead_tasks_cal_booking ON public.lead_tasks (tenant_id, description) WHERE description LIKE 'cal:%';

RESET lock_timeout;
NOTIFY pgrst, 'reload schema';
