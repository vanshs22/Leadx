-- Saved leads are shared across a city's sub-areas and every spelling of a trade. The app sends both lists.
-- Same function as in the lead bank migration otherwise.
DROP FUNCTION IF EXISTS public.leadx_bulk_from_bank(uuid, integer);

CREATE FUNCTION public.leadx_bulk_from_bank(p_order_id uuid, p_n integer, p_trades text[] DEFAULT NULL, p_towns text[] DEFAULT NULL)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public SET jit = off AS $$
DECLARE
  o public.bulk_orders%ROWTYPE;
  v_ids uuid[]; v_waiting integer; v_seq integer; v_new integer; v_at integer := 0; v_step integer;
BEGIN
  SELECT * INTO o FROM bulk_orders WHERE id = p_order_id FOR UPDATE;
  IF NOT FOUND THEN RETURN 0; END IF;
  SELECT count(*) FILTER (WHERE state = 'waiting'), COALESCE(max(seq) + 1, 0) INTO v_waiting, v_seq FROM bulk_order_items WHERE order_id = o.id;
  IF v_waiting >= p_n THEN RETURN v_waiting; END IF;
  -- Fewest customers first, then the longest since the last sale, then the best score.
  SELECT array_agg(g.id ORDER BY s.sold, s.last_at NULLS FIRST, sc.total_score DESC NULLS LAST,
                   COALESCE(g.last_verified_at, g.last_discovered_at) DESC NULLS LAST, g.id) INTO v_ids
    FROM leads_global g LEFT JOIN scores sc ON sc.lead_id = g.id
    CROSS JOIN LATERAL (SELECT count(DISTINCT a.tenant_id) AS sold, max(COALESCE(a.delivered_at, a.created_at)) AS last_at, COALESCE(bool_or(a.tenant_id = o.tenant_id), false) AS mine
                          FROM lead_assignments a WHERE a.lead_id = g.id) s
   WHERE lower(g.category) = ANY (COALESCE(p_trades, ARRAY[lower(o.vertical)])) AND g.raw_data->>'country' = o.country AND NOT s.mine
     AND (o.city IS NULL OR lower(g.city) = lower(o.city) OR lower(g.city) = ANY (p_towns))
     AND (o.region IS NULL OR upper(replace(g.state, o.country || '-', '')) = upper(replace(o.region, o.country || '-', '')))
     AND CASE o.require_contact WHEN 'phone' THEN COALESCE(g.phone_normalized, g.raw_data->>'phone_normalized') IS NOT NULL
              WHEN 'email' THEN g.email IS NOT NULL AND COALESCE(g.email_status, '') <> 'invalid' WHEN 'website' THEN g.website IS NOT NULL
              ELSE COALESCE(g.phone_normalized, g.raw_data->>'phone_normalized', g.email, g.website) IS NOT NULL END
     AND NOT EXISTS (SELECT 1 FROM bulk_order_items i WHERE i.order_id = o.id AND i.source_id = 'bank:' || g.id);
  v_step := GREATEST(p_n, 1000);
  WHILE v_waiting < p_n AND v_at < COALESCE(cardinality(v_ids), 0) LOOP
    INSERT INTO bulk_order_items (order_id, source_id, seq, lead)
    SELECT o.id, 'bank:' || g.id, v_seq + row_number() OVER (ORDER BY c.place)::int - 1, jsonb_strip_nulls(jsonb_build_object(
             'name', g.name, 'phone_normalized', COALESCE(g.phone_normalized, g.raw_data->>'phone_normalized'), 'phone_e164', g.phone_e164, 'website', g.website,
             'website_domain', g.website_domain, 'email', g.email, 'address', g.address, 'city', g.city, 'state', g.state, 'category', g.category,
             'source', g.source, 'source_url', g.source_url, 'owner_name', e.owner_name, 'fingerprint', g.fingerprint,
             'score', sc.total_score, 'tier', COALESCE(sc.tier, 'C'), 'reasoning', sc.reasoning, 'raw_data', jsonb_build_object('source_id', 'bank:' || g.id, 'country', o.country)))
      FROM unnest(v_ids[v_at + 1 : v_at + v_step]) WITH ORDINALITY c(id, place)
      JOIN leadx_reuse_reasons(v_ids[v_at + 1 : v_at + v_step], o.tenant_id, o.offer_category) r ON r.lead_id = c.id AND r.reason IS NULL
      JOIN leads_global g ON g.id = c.id LEFT JOIN enrichment e ON e.lead_id = g.id LEFT JOIN scores sc ON sc.lead_id = g.id
     ORDER BY c.place LIMIT p_n - v_waiting ON CONFLICT DO NOTHING;
    GET DIAGNOSTICS v_new = ROW_COUNT;
    v_waiting := v_waiting + v_new; v_seq := v_seq + v_new; v_at := v_at + v_step;
  END LOOP;
  RETURN v_waiting;
END $$;

REVOKE ALL ON FUNCTION public.leadx_bulk_from_bank(uuid, integer, text[], text[]) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_bulk_from_bank(uuid, integer, text[], text[]) TO service_role;

NOTIFY pgrst, 'reload schema';
