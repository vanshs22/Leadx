-- Two indexes of 20261225000300 already existed as idx_schedules_due_runtime and idx_schedules_tenant_runtime. No data is touched.
DROP INDEX IF EXISTS public.idx_campaign_schedules_due;
DROP INDEX IF EXISTS public.idx_campaign_schedules_tenant;

ALTER FUNCTION public.leadx_extra_used(integer, integer, integer, integer) SET search_path = public;
