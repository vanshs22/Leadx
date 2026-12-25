-- Crypto payments: each one buys a month or a year of a plan, or a lead pack. Nothing renews. Additive.

ALTER TABLE public.tenants ADD COLUMN IF NOT EXISTS crypto_paid_until timestamptz;
CREATE INDEX IF NOT EXISTS idx_tenants_crypto_paid_until ON public.tenants (crypto_paid_until) WHERE crypto_paid_until IS NOT NULL;

-- A client uses its agency's quota unless it pays for its own plan, by card or with crypto.
CREATE OR REPLACE FUNCTION public.leadx_in_agency_pool(t public.tenants)
RETURNS boolean LANGUAGE sql STABLE SET search_path = public AS $$
  SELECT t.parent_tenant_id IS NOT NULL
     AND ((COALESCE(t.stripe_subscription_id, t.razorpay_subscription_id) IS NULL AND t.crypto_paid_until IS NULL) OR t.plan = 'free')
$$;

-- One row per payment page, with the price that must be paid. state 'refund': paid, but not wanted.
CREATE TABLE IF NOT EXISTS public.crypto_payments (
  payment_ref text PRIMARY KEY,     -- NOWPayments invoice
  payment_id text,                  -- the payment made from it that was seen last
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
  plan text CHECK (plan IN ('starter', 'growth', 'agency', 'managed')),
  billing_interval text CHECK (billing_interval IN ('monthly', 'annual')),
  pack_kind text CHECK (pack_kind IN ('list', 'verified')),
  pack_leads integer CHECK (pack_leads > 0),
  amount integer NOT NULL CHECK (amount > 0),  -- cents
  currency text NOT NULL,
  state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'paid', 'refund')),
  paid_until timestamptz,
  notice text,                      -- the last problem that was reported to the operators
  created_at timestamptz NOT NULL DEFAULT now(),
  paid_at timestamptz,
  CHECK ((plan IS NOT NULL AND billing_interval IS NOT NULL AND pack_kind IS NULL AND pack_leads IS NULL)
      OR (plan IS NULL AND billing_interval IS NULL AND pack_kind IS NOT NULL AND pack_leads IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_crypto_payments_open ON public.crypto_payments (created_at) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS idx_crypto_payments_tenant ON public.crypto_payments (tenant_id);
ALTER TABLE public.crypto_payments ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.crypto_payments FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.crypto_payments TO service_role;

-- Applies one finished payment, once. Answers: applied, duplicate, refund, mismatch.
CREATE OR REPLACE FUNCTION public.leadx_apply_crypto_payment(p_payment_ref text, p_payment_id text, p_amount integer, p_currency text,
  p_verified_limit integer, p_list_limit integer, p_allow_tier_b boolean, p_catalog_version text, p_snapshot jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  o crypto_payments%ROWTYPE; t tenants%ROWTYPE; v_ranks text[] := ARRAY['free', 'starter', 'growth', 'agency', 'managed'];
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
    UPDATE tenants SET plan = o.plan, leads_per_month_limit = p_verified_limit, list_leads_per_month_limit = p_list_limit, allow_tier_b = p_allow_tier_b,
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
REVOKE ALL ON FUNCTION public.leadx_apply_crypto_payment(text, text, integer, text, integer, integer, boolean, text, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_apply_crypto_payment(text, text, integer, text, integer, integer, boolean, text, jsonb) TO service_role;

-- Same as before, and a workspace that paid with crypto counts as paying.
CREATE OR REPLACE FUNCTION public.leadx_customer_health(p_limit integer DEFAULT 500)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  WITH week AS (SELECT tenant_id, count(*) AS n FROM lead_assignments WHERE delivered_at >= now() - interval '7 days' GROUP BY 1),
       month AS (SELECT tenant_id, count(*) AS n FROM lead_assignments WHERE delivered_at >= date_trunc('month', now()) GROUP BY 1),
       bad AS (SELECT tenant_id, count(*) AS n FROM bad_lead_reports
                WHERE created_at >= now() - interval '7 days' AND status <> 'rejected' GROUP BY 1),
       failed AS (SELECT tenant_id, count(*) AS n FROM jobs WHERE status = 'failed' AND created_at >= now() - interval '7 days' GROUP BY 1),
       spent AS (SELECT tenant_id, sum(estimated_cost) AS usd FROM provider_usage_daily
                  WHERE day >= date_trunc('month', now())::date AND tenant_id IS NOT NULL GROUP BY 1)
  SELECT COALESCE(jsonb_agg(to_jsonb(x)), '[]'::jsonb) FROM (
    SELECT t.id AS tenant_id, t.name, t.plan, t.leads_per_month_limit AS month_limit, t.status, t.billing_status, t.created_at,
           first.delivered_at AS first_lead_at,
           (t.plan <> 'free' AND (t.stripe_subscription_id IS NOT NULL OR t.razorpay_subscription_id IS NOT NULL OR t.crypto_paid_until IS NOT NULL)
             AND t.billing_status IN ('active', 'trialing', 'past_due')) AS paying,
           COALESCE(month.n, 0) AS month_delivered, COALESCE(week.n, 0) AS week_delivered, COALESCE(bad.n, 0) AS week_bad,
           GREATEST(COALESCE(week.n, 0) - COALESCE(bad.n, 0), 0) AS week_good, COALESCE(failed.n, 0) AS week_failed_jobs,
           round(COALESCE(spent.usd, 0), 2) AS month_cost_usd
      FROM tenants t
      LEFT JOIN week ON week.tenant_id = t.id LEFT JOIN month ON month.tenant_id = t.id
      LEFT JOIN bad ON bad.tenant_id = t.id LEFT JOIN failed ON failed.tenant_id = t.id
      LEFT JOIN spent ON spent.tenant_id = t.id
      LEFT JOIN LATERAL (SELECT a.delivered_at FROM lead_assignments a
                          WHERE a.tenant_id = t.id AND a.delivered_at IS NOT NULL ORDER BY a.delivered_at LIMIT 1) first ON true
     ORDER BY COALESCE(failed.n, 0) DESC, GREATEST(COALESCE(week.n, 0) - COALESCE(bad.n, 0), 0), t.name
     LIMIT LEAST(GREATEST(p_limit, 1), 5000)) x
$$;

NOTIFY pgrst, 'reload schema';
