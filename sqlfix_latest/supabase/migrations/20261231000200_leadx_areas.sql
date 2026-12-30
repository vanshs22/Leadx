-- City boundaries, looked up once on the free map service and kept, so a busy service never shrinks an order.
CREATE TABLE IF NOT EXISTS public.leadx_areas (
  key text PRIMARY KEY,
  area jsonb NOT NULL,
  saved_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.leadx_areas ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.leadx_areas FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.leadx_areas TO service_role;

NOTIFY pgrst, 'reload schema';
