-- The export shows who to ask for: the owner's title, the team named on the business's website, and an unverified address guess.
-- Same function as before with three more columns; no table changes.
CREATE OR REPLACE FUNCTION public.leadx_export_leads(p_tenant_id uuid, p_after uuid DEFAULT NULL, p_limit integer DEFAULT 2000,
                                                     p_order_id uuid DEFAULT NULL, p_stage text DEFAULT NULL, p_tier text DEFAULT NULL)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT COALESCE(jsonb_agg(to_jsonb(x) ORDER BY x.id), '[]'::jsonb) FROM (
    SELECT a.id, g.name AS company, COALESCE(g.phone_e164, g.phone_normalized, e.phone_from_web) AS phone, COALESCE(e.email, g.email) AS email,
           COALESCE(g.email_status, 'unknown') AS email_status, g.website, e.owner_name AS owner, g.address, g.city, g.state,
           COALESCE(g.category, a.vertical) AS industry, COALESCE(a.tier, s.tier) AS tier, s.total_score AS score, ps.name AS stage,
           e.booking_platform AS booking, a.priority, g.source, a.delivered_at,
           COALESCE((SELECT m->>'title' FROM jsonb_array_elements(p.people) m
                      WHERE lower(m->>'name') = lower(e.owner_name) AND COALESCE(m->>'title', '') <> '' LIMIT 1),
                    CASE WHEN lower(g.raw_data->>'owner_title_of') = lower(e.owner_name) THEN g.raw_data->>'owner_title' END) AS owner_title,
           (SELECT string_agg(t.who, '; ') FROM (SELECT concat_ws(' - ', m->>'name', m->>'title') AS who FROM jsonb_array_elements(p.people) m
                     WHERE COALESCE(m->>'name', '') <> '' AND COALESCE(m->>'title', '') <> '' LIMIT 5) t) AS team,
           CASE WHEN COALESCE(e.email, g.email) IS NULL THEN e.raw_extraction->>'email_guess' END AS email_guess_unverified
      FROM lead_assignments a
      JOIN leads_global g ON g.id = a.lead_id
      LEFT JOIN enrichment e ON e.lead_id = g.id
      LEFT JOIN LATERAL (SELECT CASE WHEN jsonb_typeof(e.raw_extraction->'people') = 'array' THEN e.raw_extraction->'people' ELSE '[]'::jsonb END AS people) p ON true
      LEFT JOIN scores s ON s.lead_id = g.id
      LEFT JOIN pipeline_stages ps ON ps.id = a.stage_id
     WHERE a.tenant_id = p_tenant_id AND (p_after IS NULL OR a.id > p_after)
       AND (p_order_id IS NULL OR a.id IN (SELECT i.assignment_id FROM bulk_order_items i JOIN bulk_orders o ON o.id = i.order_id
                                            WHERE i.order_id = p_order_id AND i.state = 'delivered' AND o.tenant_id = p_tenant_id))
       AND (p_stage IS NULL OR ps.slug = p_stage OR ps.name = p_stage) AND (p_tier IS NULL OR COALESCE(a.tier, s.tier) = p_tier)
     ORDER BY a.id LIMIT LEAST(GREATEST(p_limit, 1), 5000)) x
$$;

REVOKE ALL ON FUNCTION public.leadx_export_leads(uuid, uuid, integer, uuid, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_export_leads(uuid, uuid, integer, uuid, text, text) TO service_role;

NOTIFY pgrst, 'reload schema';
