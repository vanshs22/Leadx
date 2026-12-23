-- Share a customer's unassigned leads evenly among named teammates, best leads first, so everyone gets good ones.
CREATE OR REPLACE FUNCTION public.leadx_share_leads(p_tenant_id uuid, p_members text[])
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  v_count integer;
BEGIN
  IF coalesce(array_length(p_members, 1), 0) = 0 THEN RETURN 0; END IF;
  PERFORM set_config('leadx.bulk', 'on', true);  -- no live-update message per row
  WITH todo AS (
    SELECT id, (row_number() OVER (ORDER BY tier NULLS LAST, delivered_at, id) - 1)::int AS n
      FROM lead_assignments WHERE tenant_id = p_tenant_id AND coalesce(assigned_to, '') = ''
  )
  UPDATE lead_assignments a SET assigned_to = p_members[1 + t.n % array_length(p_members, 1)]
    FROM todo t WHERE a.id = t.id;
  GET DIAGNOSTICS v_count = ROW_COUNT;
  PERFORM set_config('leadx.bulk', 'off', true);
  RETURN v_count;
END;
$$;
REVOKE ALL ON FUNCTION public.leadx_share_leads(uuid, text[]) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_share_leads(uuid, text[]) TO service_role;
