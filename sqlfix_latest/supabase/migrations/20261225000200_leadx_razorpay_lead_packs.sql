-- Razorpay beside Stripe, and one-time lead packs. Additive: no table, column or row is removed.

ALTER TABLE public.tenants ADD COLUMN IF NOT EXISTS razorpay_subscription_id text;
CREATE UNIQUE INDEX IF NOT EXISTS uq_tenants_razorpay_subscription ON public.tenants (razorpay_subscription_id) WHERE razorpay_subscription_id IS NOT NULL;

-- A client uses its agency's quota unless it pays for its own plan, with either provider.
CREATE OR REPLACE FUNCTION public.leadx_in_agency_pool(t public.tenants)
RETURNS boolean LANGUAGE sql STABLE SET search_path = public AS $$
  SELECT t.parent_tenant_id IS NOT NULL AND (COALESCE(t.stripe_subscription_id, t.razorpay_subscription_id) IS NULL OR t.plan = 'free')
$$;

-- One row per paid pack. The payment id is the key, so a repeated webhook adds nothing.
CREATE TABLE IF NOT EXISTS public.lead_pack_purchases (
  payment_ref text PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('list', 'verified')),
  leads integer NOT NULL CHECK (leads > 0),
  amount integer NOT NULL,          -- smallest unit of the currency
  currency text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_lead_pack_purchases_tenant ON public.lead_pack_purchases (tenant_id, created_at DESC);
ALTER TABLE public.lead_pack_purchases ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.lead_pack_purchases FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.lead_pack_purchases TO service_role;

-- Every payment page that was opened, so that a payment whose webhook got lost is still found. state 'refund': paid, but not wanted (a second or smaller plan).
CREATE TABLE IF NOT EXISTS public.billing_checkouts (
  payment_ref text PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
  state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'paid', 'refund')),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_billing_checkouts_open ON public.billing_checkouts (created_at) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS idx_billing_checkouts_tenant ON public.billing_checkouts (tenant_id);
ALTER TABLE public.billing_checkouts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.billing_checkouts FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.billing_checkouts TO service_role;

-- Extra leads (packs and credits) are used after the plan's own leads and do not end with the month.
-- How many of them were used is counted when it happens. Working it out later from the limit would be wrong: limits change,
-- and an agency can change its own by moving leads to and from its clients.
ALTER TABLE public.usage_log
  ADD COLUMN IF NOT EXISTS verified_extra_used integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS list_extra_used integer NOT NULL DEFAULT 0;

-- shortcut: a request that ends after the month does not add back to what was carried over; revisit if a customer reports it.
CREATE OR REPLACE FUNCTION public.leadx_unused_extra(p_tenant_id uuid)
RETURNS TABLE (verified integer, list integer) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT GREATEST(rollover_credits - verified_extra_used, 0), GREATEST(list_extra - list_extra_used, 0)
    FROM usage_log WHERE tenant_id = p_tenant_id AND period < date_trunc('month', now())::date
   ORDER BY period DESC LIMIT 1
$$;

-- New value of the counter after usage went from p_before to p_after: leads above the limit are extra, and what is given back is extra first.
CREATE OR REPLACE FUNCTION public.leadx_extra_used(p_counter integer, p_before integer, p_after integer, p_limit integer)
RETURNS integer LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN p_after > p_before THEN p_counter + LEAST(p_after - p_before, GREATEST(p_after - GREATEST(p_limit, 0), 0))
              ELSE GREATEST(p_counter - (p_before - p_after), 0) END
$$;

CREATE OR REPLACE FUNCTION public.leadx_usage_extra()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE u record;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.period = date_trunc('month', now())::date THEN
      SELECT * INTO u FROM leadx_unused_extra(NEW.tenant_id);
      NEW.rollover_credits := COALESCE(NEW.rollover_credits, 0) + COALESCE(u.verified, 0);
      NEW.list_extra := COALESCE(NEW.list_extra, 0) + COALESCE(u.list, 0);
    END IF;
  ELSE
    IF NEW.leads_delivered + NEW.quota_reserved <> OLD.leads_delivered + OLD.quota_reserved THEN
      NEW.verified_extra_used := leadx_extra_used(NEW.verified_extra_used, OLD.leads_delivered + OLD.quota_reserved, NEW.leads_delivered + NEW.quota_reserved, leadx_quota_limit(NEW.tenant_id, 'verified'));
    END IF;
    IF NEW.list_delivered <> OLD.list_delivered THEN
      NEW.list_extra_used := leadx_extra_used(NEW.list_extra_used, OLD.list_delivered, NEW.list_delivered, leadx_quota_limit(NEW.tenant_id, 'list'));
    END IF;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_usage_extra_carry ON public.usage_log;
CREATE TRIGGER trg_usage_extra_carry BEFORE INSERT ON public.usage_log FOR EACH ROW EXECUTE FUNCTION public.leadx_usage_extra();
DROP TRIGGER IF EXISTS trg_usage_extra_used ON public.usage_log;
CREATE TRIGGER trg_usage_extra_used BEFORE UPDATE ON public.usage_log FOR EACH ROW
  WHEN ((NEW.rollover_credits > 0 OR NEW.list_extra > 0) AND NEW.period >= date_trunc('month', now())::date)
  EXECUTE FUNCTION public.leadx_usage_extra();

-- Same answer as before, but a month without a usage row yet already shows what was carried over.
CREATE OR REPLACE FUNCTION public.leadx_quota(p_tenant_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT jsonb_build_object(
    'verified', jsonb_build_object('limit', GREATEST(l.v, 0), 'extra', l.ve, 'used', l.vu, 'reserved', l.vr, 'left', GREATEST(l.v + l.ve - l.vu - l.vr, 0)),
    'list', jsonb_build_object('limit', GREATEST(l.b, 0), 'extra', l.be, 'used', l.bu, 'reserved', 0, 'left', GREATEST(l.b + l.be - l.bu, 0)))
  FROM (SELECT leadx_quota_limit(p_tenant_id, 'verified') AS v, leadx_quota_limit(p_tenant_id, 'list') AS b,
               COALESCE(u.rollover_credits, c.verified, 0) AS ve, COALESCE(u.leads_delivered, 0) AS vu, COALESCE(u.quota_reserved, 0) AS vr,
               COALESCE(u.list_extra, c.list, 0) AS be, COALESCE(u.list_delivered, 0) AS bu
          FROM (SELECT 1) one
          LEFT JOIN usage_log u ON u.tenant_id = p_tenant_id AND u.period = date_trunc('month', now())::date
          LEFT JOIN leadx_unused_extra(p_tenant_id) c ON u.tenant_id IS NULL) l
$$;

CREATE OR REPLACE FUNCTION public.leadx_add_lead_pack(p_tenant_id uuid, p_payment_ref text, p_kind text, p_leads integer, p_amount integer, p_currency text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE p date := date_trunc('month', now())::date;
BEGIN
  PERFORM 1 FROM tenants WHERE id = p_tenant_id FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'tenant_not_found'; END IF;
  INSERT INTO lead_pack_purchases (payment_ref, tenant_id, kind, leads, amount, currency)
  VALUES (p_payment_ref, p_tenant_id, p_kind, p_leads, p_amount, p_currency) ON CONFLICT (payment_ref) DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  UPDATE billing_checkouts SET state = 'paid' WHERE payment_ref = p_payment_ref;
  INSERT INTO usage_log (tenant_id, period) VALUES (p_tenant_id, p) ON CONFLICT (tenant_id, period) DO NOTHING;
  -- After a move to a smaller plan the month can already be over its limit. The pack must still give all its leads.
  UPDATE usage_log u
     SET rollover_credits = u.rollover_credits + CASE p_kind WHEN 'verified' THEN p_leads + d.over_verified ELSE 0 END,
         list_extra = u.list_extra + CASE p_kind WHEN 'list' THEN p_leads + d.over_list ELSE 0 END,
         verified_extra_used = u.verified_extra_used + CASE p_kind WHEN 'verified' THEN d.over_verified ELSE 0 END,
         list_extra_used = u.list_extra_used + CASE p_kind WHEN 'list' THEN d.over_list ELSE 0 END,
         updated_at = now()
    FROM (SELECT GREATEST(leads_delivered + quota_reserved - rollover_credits - leadx_quota_limit(p_tenant_id, 'verified'), 0) AS over_verified,
                 GREATEST(list_delivered - list_extra - leadx_quota_limit(p_tenant_id, 'list'), 0) AS over_list
            FROM usage_log WHERE tenant_id = p_tenant_id AND period = p) d
   WHERE u.tenant_id = p_tenant_id AND u.period = p;
  RETURN true;
END $$;

REVOKE ALL ON FUNCTION public.leadx_unused_extra(uuid) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.leadx_usage_extra(), public.leadx_extra_used(integer, integer, integer, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.leadx_add_lead_pack(uuid, text, text, integer, integer, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_unused_extra(uuid), public.leadx_extra_used(integer, integer, integer, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.leadx_add_lead_pack(uuid, text, text, integer, integer, text) TO service_role;

NOTIFY pgrst, 'reload schema';
