-- These run with the owner's rights and do not check who is asking, and only the server calls them.
-- Postgres lets everyone run a new function unless it is revoked, so anyone holding the public key could read a
-- customer's dashboard by id.
REVOKE ALL ON FUNCTION public.crm_dashboard_snapshot(uuid), public.seed_default_stages(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.crm_dashboard_snapshot(uuid), public.seed_default_stages(uuid) TO service_role;
