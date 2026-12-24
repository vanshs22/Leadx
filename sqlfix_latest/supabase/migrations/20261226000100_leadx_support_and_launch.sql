-- Read-only "view as customer" for support, with a record of who looked and why; and the numbers for launching in steps.

CREATE TABLE IF NOT EXISTS public.support_views (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  admin_user_id uuid NOT NULL,
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
  reason text NOT NULL CHECK (length(btrim(reason)) >= 5),
  started_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL DEFAULT now() + interval '30 minutes',
  ended_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_support_views_tenant ON public.support_views (tenant_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_support_views_admin ON public.support_views (admin_user_id, started_at DESC);
ALTER TABLE public.support_views ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.support_views FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.support_views TO service_role;

-- Same columns as before, plus when the customer joined, got the first lead, whether they pay, and what their providers cost this month.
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
           (t.plan <> 'free' AND (t.stripe_subscription_id IS NOT NULL OR t.razorpay_subscription_id IS NOT NULL)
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
REVOKE ALL ON FUNCTION public.leadx_customer_health(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_customer_health(integer) TO service_role;

NOTIFY pgrst, 'reload schema';
