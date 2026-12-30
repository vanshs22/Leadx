-- Referrals, and counts of saved businesses by trade and town for the public pages. Counts only, never a name.
ALTER TABLE public.tenants
  ADD COLUMN IF NOT EXISTS referred_by uuid REFERENCES public.tenants(id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS referral_rewarded_at timestamptz;

CREATE OR REPLACE FUNCTION public.leadx_area_counts(p_min integer)
RETURNS TABLE(trade text, city text, state text, leads bigint) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT lower(g.category), initcap(lower(g.city)), upper(g.state), count(*)
    FROM leads_global g
   WHERE COALESCE(g.city, '') <> '' AND COALESCE(g.category, '') <> '' AND COALESCE(g.state, '') <> ''
     AND upper(COALESCE(g.business_status, '')) NOT LIKE 'CLOSED%'
   GROUP BY 1, 2, 3 HAVING count(*) >= GREATEST(p_min, 20)
   ORDER BY 4 DESC LIMIT 2000
$$;
REVOKE ALL ON FUNCTION public.leadx_area_counts(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_area_counts(integer) TO service_role;
NOTIFY pgrst, 'reload schema';
