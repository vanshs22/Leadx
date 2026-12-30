-- How far an order has searched and where its leads came from.
ALTER TABLE public.bulk_orders ADD COLUMN IF NOT EXISTS progress jsonb NOT NULL DEFAULT '{}'::jsonb;

CREATE OR REPLACE FUNCTION public.leadx_bulk_receipt(p_order_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT jsonb_build_object(
    'found', count(i.source_id) + u.n, 'delivered', count(*) FILTER (WHERE state = 'delivered'), 'rejected', count(*) FILTER (WHERE state = 'rejected'),
    'already_yours', count(*) FILTER (WHERE state = 'already_yours'), 'waiting', count(*) FILTER (WHERE state = 'waiting') + u.n,
    'with_website', count(*) FILTER (WHERE state = 'delivered' AND lead->>'website' IS NOT NULL),
    'with_phone', count(*) FILTER (WHERE state = 'delivered' AND COALESCE(NULLIF(lead->>'phone_e164', ''), NULLIF(lead->>'phone_normalized', ''), NULLIF(e.phone_from_web, '')) IS NOT NULL),
    'with_email', count(*) FILTER (WHERE state = 'delivered' AND COALESCE(NULLIF(lead->>'email', ''), NULLIF(e.email, '')) IS NOT NULL),
    'with_owner', count(*) FILTER (WHERE state = 'delivered' AND COALESCE(NULLIF(lead->>'owner_name', ''), NULLIF(e.owner_name, '')) IS NOT NULL),
    'filled_in', count(*) FILTER (WHERE state = 'delivered' AND filled_at IS NOT NULL),
    'sources', COALESCE((SELECT jsonb_object_agg(source, n) FROM (SELECT split_part(source_id, ':', 1) AS source, count(*) n FROM bulk_order_items
                          WHERE order_id = p_order_id AND state = 'delivered' GROUP BY 1) s), '{}'::jsonb),
    'reasons', COALESCE((SELECT jsonb_object_agg(reason, n) FROM (SELECT reason, count(*) n FROM bulk_order_items
                          WHERE order_id = p_order_id AND state = 'rejected' GROUP BY reason) r), '{}'::jsonb))
  FROM (SELECT COALESCE((SELECT unused FROM bulk_orders WHERE id = p_order_id), 0) AS n) u
  LEFT JOIN bulk_order_items i ON i.order_id = p_order_id AND i.source_id IS NOT NULL
  LEFT JOIN enrichment e ON e.lead_id = i.lead_id  -- one row per business
  GROUP BY u.n
$$;

REVOKE ALL ON FUNCTION public.leadx_bulk_receipt(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_bulk_receipt(uuid) TO service_role;

NOTIFY pgrst, 'reload schema';
