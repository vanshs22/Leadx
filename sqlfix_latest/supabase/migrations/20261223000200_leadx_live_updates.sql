-- Live updates for changes the per-row triggers cannot see. Additive and idempotent.

-- Enrichment writes to leads_global, which belongs to no tenant. Tell each tenant that holds one of the changed leads.
-- One message per tenant and statement, metadata only: clients read the authoritative data from the API.
CREATE OR REPLACE FUNCTION public.leadx_broadcast_global_leads() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  tid uuid;
BEGIN
  FOR tid IN
    SELECT DISTINCT a.tenant_id FROM public.lead_assignments a JOIN changed c ON c.id = a.lead_id
  LOOP
    BEGIN
      PERFORM realtime.send(jsonb_build_object('table', 'leads_global', 'event', 'update'), 'crm_change', 'crm:' || tid::text, true);
    EXCEPTION WHEN others THEN
      NULL; -- realtime availability must not roll back the lead update
    END;
  END LOOP;
  RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION public.leadx_broadcast_global_leads() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_broadcast_global_leads() TO service_role;

DROP TRIGGER IF EXISTS leadx_global_leads_broadcast ON public.leads_global;
CREATE TRIGGER leadx_global_leads_broadcast
AFTER UPDATE ON public.leads_global
REFERENCING NEW TABLE AS changed
FOR EACH STATEMENT EXECUTE FUNCTION public.leadx_broadcast_global_leads();

-- Agent missions belong to a tenant and are shown live on the growth page.
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['agent_missions', 'agent_mission_tasks'] LOOP
    IF to_regclass('public.' || t) IS NOT NULL THEN
      EXECUTE format('DROP TRIGGER IF EXISTS leadx_event_capture ON public.%I', t);
      EXECUTE format('CREATE TRIGGER leadx_event_capture AFTER INSERT OR UPDATE OR DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.leadx_capture_event()', t);
    END IF;
  END LOOP;
END $$;
