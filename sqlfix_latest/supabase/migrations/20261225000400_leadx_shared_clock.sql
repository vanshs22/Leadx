-- One clock for all workers, and no leftovers of finished orders.
-- Clock: a timed job starts once per interval, however many workers run and however often they restart.

CREATE TABLE IF NOT EXISTS public.worker_clock (
  kind text PRIMARY KEY,
  last_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.worker_clock ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.worker_clock FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.worker_clock TO service_role;

-- p_every: {"job kind": seconds}. Returns the kinds that this caller must start now. A kind seen for the first time only starts its clock.
CREATE OR REPLACE FUNCTION public.leadx_clock_due(p_every jsonb)
RETURNS SETOF text LANGUAGE sql SECURITY DEFINER SET search_path = public AS $$
  INSERT INTO worker_clock (kind) SELECT k FROM jsonb_object_keys(p_every) k ON CONFLICT (kind) DO NOTHING;
  UPDATE worker_clock c SET last_at = now()
    FROM (SELECT kind FROM worker_clock WHERE last_at <= now() - make_interval(secs => (p_every->>kind)::float8) ORDER BY kind FOR UPDATE SKIP LOCKED) due
   WHERE c.kind = due.kind RETURNING c.kind;
$$;
REVOKE ALL ON FUNCTION public.leadx_clock_due(jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_clock_due(jsonb) TO service_role;

-- A finished order never uses its leftover candidates again. They are half of the database size of an order, so only their number is kept, for the receipt.
ALTER TABLE public.bulk_orders ADD COLUMN IF NOT EXISTS unused integer NOT NULL DEFAULT 0;

CREATE OR REPLACE FUNCTION public.leadx_bulk_tidy(p_order_id uuid)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE v_gone integer;
BEGIN
  PERFORM 1 FROM bulk_orders WHERE id = p_order_id AND status = 'completed' FOR UPDATE;
  IF NOT FOUND THEN RETURN 0; END IF;
  DELETE FROM bulk_order_items WHERE order_id = p_order_id AND state = 'waiting';
  GET DIAGNOSTICS v_gone = ROW_COUNT;
  UPDATE bulk_orders SET unused = unused + v_gone WHERE id = p_order_id AND v_gone > 0;
  RETURN v_gone;
END $$;

CREATE OR REPLACE FUNCTION public.leadx_bulk_receipt(p_order_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT jsonb_build_object(
    'found', count(i.source_id) + u.n, 'delivered', count(*) FILTER (WHERE state = 'delivered'), 'rejected', count(*) FILTER (WHERE state = 'rejected'),
    'already_yours', count(*) FILTER (WHERE state = 'already_yours'), 'waiting', count(*) FILTER (WHERE state = 'waiting') + u.n,
    'with_website', count(*) FILTER (WHERE state = 'delivered' AND lead->>'website' IS NOT NULL),
    'filled_in', count(*) FILTER (WHERE state = 'delivered' AND filled_at IS NOT NULL),
    'reasons', COALESCE((SELECT jsonb_object_agg(reason, n) FROM (SELECT reason, count(*) n FROM bulk_order_items
                          WHERE order_id = p_order_id AND state = 'rejected' GROUP BY reason) r), '{}'::jsonb))
  FROM (SELECT COALESCE((SELECT unused FROM bulk_orders WHERE id = p_order_id), 0) AS n) u
  LEFT JOIN bulk_order_items i ON i.order_id = p_order_id AND i.source_id IS NOT NULL
  GROUP BY u.n
$$;
REVOKE ALL ON FUNCTION public.leadx_bulk_tidy(uuid), public.leadx_bulk_receipt(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.leadx_bulk_tidy(uuid), public.leadx_bulk_receipt(uuid) TO service_role;

NOTIFY pgrst, 'reload schema';
