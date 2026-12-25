-- Starter now gives 300 verified leads a month instead of 100. Only rows that still have the old plan value change:
-- other limits were set by hand, and a client that uses its agency's quota keeps the share it was given. Safe to run again.
UPDATE public.tenants t SET leads_per_month_limit = 300
 WHERE t.plan = 'starter' AND t.leads_per_month_limit = 100 AND NOT public.leadx_in_agency_pool(t);

-- A change to Starter that waits for the end of the paid period.
UPDATE public.tenants SET pending_leads_per_month_limit = 300
 WHERE pending_plan = 'starter' AND pending_leads_per_month_limit = 100;
