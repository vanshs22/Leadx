-- Two monthly quotas and an honest agency pool. Additive: no table, column or row is removed.
--   verified leads: tenants.leads_per_month_limit      with usage_log.leads_delivered, quota_reserved, rollover_credits (as before)
--   list leads:     tenants.list_leads_per_month_limit with usage_log.list_delivered, list_extra (bulk orders; NULL limit = same as verified)

ALTER TABLE public.tenants
  ADD COLUMN IF NOT EXISTS list_leads_per_month_limit integer CHECK (list_leads_per_month_limit >= 0),
  ADD COLUMN IF NOT EXISTS pending_list_leads_per_month_limit integer;
ALTER TABLE public.usage_log
  ADD COLUMN IF NOT EXISTS list_delivered integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS list_extra integer NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_tenants_parent ON public.tenants (parent_tenant_id) WHERE parent_tenant_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_lead_credits_assignment ON public.lead_credits (assignment_id);

-- The managed plan.
ALTER TABLE public.tenants DROP CONSTRAINT IF EXISTS tenants_plan_check_15_4;
ALTER TABLE public.tenants ADD CONSTRAINT tenants_plan_check_15_4 CHECK (plan IN ('free','starter','growth','agency','managed'));
ALTER TABLE public.tenants DROP CONSTRAINT IF EXISTS tenants_pending_plan_check_15_5;
ALTER TABLE public.tenants ADD CONSTRAINT tenants_pending_plan_check_15_5
  CHECK (pending_plan IS NULL OR pending_plan IN ('free','starter','growth','agency','managed'));

-- A client uses its agency's quota unless it pays for its own plan.
CREATE OR REPLACE FUNCTION public.leadx_in_agency_pool(t public.tenants)
RETURNS boolean LANGUAGE sql STABLE SET search_path = public AS $$
  SELECT t.parent_tenant_id IS NOT NULL AND (t.stripe_subscription_id IS NULL OR t.plan = 'free')
$$;

-- What a customer may use this month before top-ups. It can be negative when an agency gave away more than it still has.
--   Agency: its own limit minus, for every client, the larger of what the client was given and what it already used.
--   Client: its share. When the agency's plan shrinks below what it gave out, every client shrinks in the same proportion.
--   A client that pays for its own plan is outside the agency pool.
CREATE OR REPLACE FUNCTION public.leadx_quota_limit(p_tenant_id uuid, p_kind text DEFAULT 'verified', p_without_client uuid DEFAULT NULL)
RETURNS integer LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = public AS $$
DECLARE
  t tenants%ROWTYPE; v_own bigint; v_pool bigint; v_given bigint; p date := date_trunc('month', now())::date;
BEGIN
  SELECT * INTO t FROM tenants WHERE id = p_tenant_id;
  IF NOT FOUND THEN RETURN 0; END IF;
  v_own := CASE p_kind WHEN 'list' THEN COALESCE(t.list_leads_per_month_limit, t.leads_per_month_limit) ELSE t.leads_per_month_limit END;
  v_own := COALESCE(v_own, 0);
  IF leadx_in_agency_pool(t) THEN
    SELECT COALESCE(CASE p_kind WHEN 'list' THEN COALESCE(a.list_leads_per_month_limit, a.leads_per_month_limit) ELSE a.leads_per_month_limit END, 0)
      INTO v_pool FROM tenants a WHERE a.id = t.parent_tenant_id;
    SELECT COALESCE(sum(CASE p_kind WHEN 'list' THEN COALESCE(c.list_leads_per_month_limit, c.leads_per_month_limit) ELSE c.leads_per_month_limit END), 0)
      INTO v_given FROM tenants c WHERE c.parent_tenant_id = t.parent_tenant_id AND leadx_in_agency_pool(c);
    IF v_given > v_pool THEN v_own := v_own * v_pool / v_given; END IF;
    RETURN v_own;
  END IF;
  SELECT COALESCE(sum(GREATEST(
           COALESCE(CASE p_kind WHEN 'list' THEN COALESCE(c.list_leads_per_month_limit, c.leads_per_month_limit) ELSE c.leads_per_month_limit END, 0),
           COALESCE(CASE p_kind WHEN 'list' THEN u.list_delivered ELSE u.leads_delivered + u.quota_reserved END, 0))), 0)
    INTO v_given
    FROM tenants c LEFT JOIN usage_log u ON u.tenant_id = c.id AND u.period = p
   WHERE c.parent_tenant_id = p_tenant_id AND leadx_in_agency_pool(c) AND c.id IS DISTINCT FROM p_without_client;
  RETURN v_own - v_given;
END $$;

-- The one answer for every screen and every check.
CREATE OR REPLACE FUNCTION public.leadx_quota(p_tenant_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT jsonb_build_object(
    'verified', jsonb_build_object('limit', GREATEST(l.v, 0), 'extra', l.ve, 'used', l.vu, 'reserved', l.vr, 'left', GREATEST(l.v + l.ve - l.vu - l.vr, 0)),
    'list', jsonb_build_object('limit', GREATEST(l.b, 0), 'extra', l.be, 'used', l.bu, 'reserved', 0, 'left', GREATEST(l.b + l.be - l.bu, 0)))
  FROM (SELECT leadx_quota_limit(p_tenant_id, 'verified') AS v, leadx_quota_limit(p_tenant_id, 'list') AS b,
               COALESCE(u.rollover_credits, 0) AS ve, COALESCE(u.leads_delivered, 0) AS vu, COALESCE(u.quota_reserved, 0) AS vr,
               COALESCE(u.list_extra, 0) AS be, COALESCE(u.list_delivered, 0) AS bu
          FROM (SELECT 1) one LEFT JOIN usage_log u ON u.tenant_id = p_tenant_id AND u.period = date_trunc('month', now())::date) l
$$;

CREATE OR REPLACE FUNCTION public.tenant_quota_remaining(p_tenant_id uuid)
RETURNS int LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT (leadx_quota(p_tenant_id)->'verified'->>'left')::int
$$;

-- These three ignored top-ups and the agency pool.
CREATE OR REPLACE FUNCTION public.reserve_tenant_lead_slot(p_tenant_id uuid, p_tier text DEFAULT 'A')
RETURNS boolean LANGUAGE plpgsql SET search_path = public AS $$
DECLARE p date := date_trunc('month', now())::date; v_left int;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  IF NOT FOUND THEN RETURN false; END IF;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT leadx_quota_limit(p_tenant_id) + COALESCE(rollover_credits, 0) - leads_delivered - quota_reserved
    INTO v_left FROM usage_log WHERE tenant_id = p_tenant_id AND period = p FOR UPDATE;
  IF v_left <= 0 THEN RETURN false; END IF;
  UPDATE usage_log
     SET leads_delivered = leads_delivered + 1,
         tier_a_count = tier_a_count + (upper(COALESCE(p_tier, 'A')) = 'A')::int,
         tier_b_count = tier_b_count + (upper(COALESCE(p_tier, 'A')) = 'B')::int,
         tier_c_count = tier_c_count + (upper(COALESCE(p_tier, 'A')) = 'C')::int,
         updated_at = now()
   WHERE tenant_id = p_tenant_id AND period = p;
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.reserve_tenant_discovery_quota(p_tenant_id uuid, p_requested int)
RETURNS jsonb LANGUAGE plpgsql SET search_path = public AS $$
DECLARE p date := date_trunc('month', now())::date; v_left int; v_granted int;
BEGIN
  IF p_requested IS NULL OR p_requested <= 0 THEN RETURN jsonb_build_object('ok', false, 'granted', 0, 'reason', 'invalid_amount'); END IF;
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok', false, 'granted', 0, 'reason', 'tenant_not_found'); END IF;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT leadx_quota_limit(p_tenant_id) + COALESCE(rollover_credits, 0) - leads_delivered - quota_reserved
    INTO v_left FROM usage_log WHERE tenant_id = p_tenant_id AND period = p FOR UPDATE;
  v_granted := LEAST(p_requested, GREATEST(v_left, 0));
  IF v_granted <= 0 THEN RETURN jsonb_build_object('ok', false, 'granted', 0, 'reason', 'quota_exhausted'); END IF;
  UPDATE usage_log SET quota_reserved = quota_reserved + v_granted, updated_at = now() WHERE tenant_id = p_tenant_id AND period = p;
  RETURN jsonb_build_object('ok', true, 'granted', v_granted);
END $$;

CREATE OR REPLACE FUNCTION public.leadx_reserve_discovery_quota(
  p_reservation_id uuid, p_tenant_id uuid, p_request_id uuid, p_requested integer, p_settlement_key text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE p date := date_trunc('month', now())::date; v_left integer; v_existing quota_reservations%ROWTYPE;
BEGIN
  IF p_reservation_id IS NULL OR p_tenant_id IS NULL OR p_request_id IS NULL
     OR p_requested IS NULL OR p_requested <= 0 OR NULLIF(btrim(COALESCE(p_settlement_key, '')), '') IS NULL THEN
    RETURN jsonb_build_object('ok', false, 'reason', 'invalid_reservation');
  END IF;
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok', false, 'reason', 'tenant_not_found'); END IF;
  SELECT * INTO v_existing FROM quota_reservations WHERE tenant_id = p_tenant_id AND settlement_key = p_settlement_key FOR UPDATE;
  IF FOUND THEN
    RETURN jsonb_build_object('ok', true, 'replayed', true, 'reservation_id', v_existing.id, 'granted', v_existing.reserved_quantity, 'status', v_existing.status);
  END IF;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT GREATEST(leadx_quota_limit(p_tenant_id) + COALESCE(rollover_credits, 0) - leads_delivered - quota_reserved, 0)
    INTO v_left FROM usage_log WHERE tenant_id = p_tenant_id AND period = p FOR UPDATE;
  IF v_left < p_requested THEN RETURN jsonb_build_object('ok', false, 'reason', 'quota_exhausted', 'granted', v_left); END IF;
  INSERT INTO quota_reservations (id, tenant_id, request_id, requested_quantity, reserved_quantity, settlement_key)
  VALUES (p_reservation_id, p_tenant_id, p_request_id, p_requested, p_requested, p_settlement_key);
  UPDATE usage_log SET quota_reserved = quota_reserved + p_requested, updated_at = now() WHERE tenant_id = p_tenant_id AND period = p;
  RETURN jsonb_build_object('ok', true, 'replayed', false, 'reservation_id', p_reservation_id, 'granted', p_requested);
END $$;

-- Request accounting. A lead was counted when it was assigned and again when the request ended; a rejected request, or one approved for
-- fewer leads, never gave its reservation back; and a request that crossed midnight on the 1st was not counted at all.
-- Now: assigning a lead moves one from reserved to delivered, ending a request frees only what is left, and both use the month of the reservation.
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
     SET quota_reserved = GREATEST(quota_reserved - 1, 0), leads_delivered = leads_delivered + 1,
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
  UPDATE usage_log SET quota_reserved = GREATEST(quota_reserved - CASE WHEN v_used IS NULL THEN r.reserved_quantity ELSE v_free END, 0),
         leads_delivered = leads_delivered + CASE WHEN v_used IS NULL THEN r.reserved_quantity - v_free ELSE 0 END, updated_at = now()
   WHERE tenant_id = p_tenant_id AND period = date_trunc('month', r.created_at)::date;
  RETURN jsonb_build_object('ok', true, 'replayed', false, 'status', v_status,
    'committed', r.reserved_quantity - v_free, 'released', v_free, 'settlement_key', p_settlement_key);
END $$;

-- Same decision function as before; a rejected or expired request now really frees its quota.
CREATE OR REPLACE FUNCTION public.leadx_transition_discovery_request(
  p_request_id uuid, p_decision text, p_actor text, p_reason text DEFAULT '',
  p_approved_leads integer DEFAULT NULL, p_now timestamptz DEFAULT now()
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=public AS $$
DECLARE r public.discovery_requests%rowtype; v_status text; v_release integer := 0;
BEGIN
  SELECT * INTO r FROM public.discovery_requests WHERE id=p_request_id FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok',false,'reason','not_found'); END IF;
  IF r.status <> 'pending_approval' THEN
    RETURN jsonb_build_object('ok',false,'reason','already_decided','status',r.status,'request',row_to_json(r));
  END IF;
  IF p_decision NOT IN ('approve','reject','expire') THEN
    RETURN jsonb_build_object('ok',false,'reason','invalid_decision');
  END IF;
  IF p_decision='approve' THEN
    IF coalesce(p_approved_leads,0) < 1 OR p_approved_leads > coalesce(r.requested_leads,p_approved_leads) THEN
      RETURN jsonb_build_object('ok',false,'reason','invalid_approved_leads');
    END IF;
    v_status := 'approved';
  ELSIF p_decision='reject' THEN v_status := 'rejected';
  ELSE v_status := 'expired';
  END IF;
  UPDATE public.discovery_requests SET
    status=v_status, approved_leads=CASE WHEN p_decision='approve' THEN p_approved_leads ELSE approved_leads END,
    admin_reason=CASE WHEN p_decision='approve' THEN p_reason ELSE admin_reason END,
    rejection_reason=CASE WHEN p_decision<>'approve' THEN p_reason ELSE rejection_reason END,
    approved_by=CASE WHEN p_decision='approve' THEN nullif(btrim(p_actor),'') ELSE approved_by END,
    approved_at=CASE WHEN p_decision='approve' THEN p_now ELSE approved_at END,
    decision_actor=nullif(btrim(p_actor),''), decision_at=p_now, updated_at=p_now,
    transition_error=NULL
  WHERE id=p_request_id AND status='pending_approval';
  IF NOT FOUND THEN RETURN jsonb_build_object('ok',false,'reason','already_decided'); END IF;
  IF p_decision <> 'approve' AND r.reservation_id IS NOT NULL THEN
    v_release := (leadx_settle_discovery_reservation(r.reservation_id, r.tenant_id,
      coalesce(r.settlement_key, 'discovery:'||r.id::text||':'||v_status), 0, 0)->>'released')::integer;
  END IF;
  SELECT * INTO r FROM public.discovery_requests WHERE id=p_request_id;
  RETURN jsonb_build_object('ok',true,'status',v_status,'released',coalesce(v_release,0),'request',row_to_json(r));
END $$;

-- An agency sets one client's two quotas. Lowering is always allowed; what the client already used stays charged to the agency.
CREATE OR REPLACE FUNCTION public.leadx_set_client_quota(p_parent uuid, p_client uuid, p_verified integer, p_list integer DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE c tenants%ROWTYPE; u usage_log%ROWTYPE; v_free_v bigint; v_free_l bigint; v_list integer; p date := date_trunc('month', now())::date;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_parent FOR UPDATE;
  SELECT * INTO c FROM tenants WHERE id = p_client AND parent_tenant_id = p_parent FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok', false, 'reason', 'client_not_found'); END IF;
  IF NOT leadx_in_agency_pool(c) THEN RETURN jsonb_build_object('ok', false, 'reason', 'client_pays_itself'); END IF;
  IF p_verified IS NULL OR p_verified < 0 OR p_list < 0 THEN RETURN jsonb_build_object('ok', false, 'reason', 'invalid_quota'); END IF;
  SELECT * INTO u FROM usage_log WHERE tenant_id = p_parent AND period = p;
  v_list := COALESCE(p_list, c.list_leads_per_month_limit, c.leads_per_month_limit, 0);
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
  UPDATE tenants SET leads_per_month_limit = p_verified, list_leads_per_month_limit = v_list WHERE id = p_client;
  RETURN jsonb_build_object('ok', true, 'verified', p_verified, 'list', v_list,
    'unallocated', GREATEST(v_free_v - p_verified, 0), 'unallocated_list', GREATEST(v_free_l - v_list, 0));
END $$;

-- Give one bad lead back, once per lead whatever the reason. A client's own reports are limited to leads of the last 14 days (the guarantee) and to
-- 20% of the month's leads (at least 5); above that a person decides.
CREATE OR REPLACE FUNCTION public.leadx_credit_lead(p_tenant_id uuid, p_assignment_id uuid, p_type text, p_detail jsonb DEFAULT '{}', p_by_client boolean DEFAULT false)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE a lead_assignments%ROWTYPE; u usage_log%ROWTYPE; v_kind text; v_given integer; p date := date_trunc('month', now())::date;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  SELECT * INTO a FROM lead_assignments WHERE id = p_assignment_id AND tenant_id = p_tenant_id;
  IF NOT FOUND THEN RETURN jsonb_build_object('ok', false, 'error', 'assignment_not_found'); END IF;
  IF EXISTS (SELECT 1 FROM lead_credits WHERE assignment_id = p_assignment_id) THEN
    RETURN jsonb_build_object('ok', true, 'already_credited', true);
  END IF;
  v_kind := CASE WHEN a.assignment_idempotency_key LIKE 'bulk:%' THEN 'list' ELSE 'verified' END;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  SELECT * INTO u FROM usage_log WHERE tenant_id = p_tenant_id AND period = p FOR UPDATE;
  IF p_by_client THEN
    IF a.delivered_at IS NULL OR a.delivered_at < now() - interval '14 days' THEN
      RETURN jsonb_build_object('ok', false, 'credited', 0, 'error', 'too_old');
    END IF;
    SELECT count(*) INTO v_given FROM lead_credits
     WHERE tenant_id = p_tenant_id AND period = p AND detail->>'source' = 'client_report' AND COALESCE(detail->>'kind', 'verified') = v_kind;
    IF v_given >= GREATEST(5, ceil(0.2 * (v_given + CASE v_kind WHEN 'list' THEN u.list_delivered ELSE u.leads_delivered END))) THEN
      RETURN jsonb_build_object('ok', false, 'credited', 0, 'error', 'monthly_cap');
    END IF;
  END IF;
  INSERT INTO lead_credits (tenant_id, assignment_id, lead_id, credit_type, amount, period, detail)
  VALUES (p_tenant_id, p_assignment_id, a.lead_id, p_type, 1, p, COALESCE(p_detail, '{}'::jsonb) || jsonb_build_object('kind', v_kind));
  -- A lead from last month cannot lower this month's count below zero, so it becomes one extra lead instead.
  IF v_kind = 'list' THEN
    UPDATE usage_log SET list_delivered = GREATEST(list_delivered - 1, 0), list_extra = list_extra + (list_delivered = 0)::int,
           leads_credited = COALESCE(leads_credited, 0) + 1, updated_at = now() WHERE id = u.id;
  ELSE
    UPDATE usage_log SET leads_delivered = GREATEST(leads_delivered - 1, 0), rollover_credits = COALESCE(rollover_credits, 0) + (leads_delivered = 0)::int,
           leads_credited = COALESCE(leads_credited, 0) + 1, updated_at = now() WHERE id = u.id;
  END IF;
  RETURN jsonb_build_object('ok', true, 'credited', 1, 'kind', v_kind, 'period', p, 'credit_type', p_type, 'lead_id', a.lead_id);
END $$;

REVOKE ALL ON FUNCTION public.leadx_quota_limit(uuid, text, uuid), public.leadx_quota(uuid), public.tenant_quota_remaining(uuid),
  public.reserve_tenant_lead_slot(uuid, text), public.reserve_tenant_discovery_quota(uuid, integer),
  public.leadx_reserve_discovery_quota(uuid, uuid, uuid, integer, text), public.leadx_set_client_quota(uuid, uuid, integer, integer),
  public.leadx_credit_lead(uuid, uuid, text, jsonb, boolean), public.consume_tenant_discovery_slot(uuid, uuid, text),
  public.release_tenant_discovery_slot(uuid, uuid), public.leadx_settle_discovery_reservation(uuid, uuid, text, integer, integer),
  public.leadx_transition_discovery_request(uuid, text, text, text, integer, timestamptz), public.leadx_in_agency_pool(public.tenants) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_quota_limit(uuid, text, uuid), public.leadx_quota(uuid), public.tenant_quota_remaining(uuid),
  public.reserve_tenant_lead_slot(uuid, text), public.reserve_tenant_discovery_quota(uuid, integer),
  public.leadx_reserve_discovery_quota(uuid, uuid, uuid, integer, text), public.leadx_set_client_quota(uuid, uuid, integer, integer),
  public.leadx_credit_lead(uuid, uuid, text, jsonb, boolean), public.consume_tenant_discovery_slot(uuid, uuid, text),
  public.release_tenant_discovery_slot(uuid, uuid), public.leadx_settle_discovery_reservation(uuid, uuid, text, integer, integer),
  public.leadx_transition_discovery_request(uuid, text, text, text, integer, timestamptz), public.leadx_in_agency_pool(public.tenants) TO service_role;

-- Same function as before, with the list quota.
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
REVOKE ALL ON FUNCTION public.leadx_bulk_deliver(uuid, integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_bulk_deliver(uuid, integer) TO service_role;

NOTIFY pgrst, 'reload schema';
