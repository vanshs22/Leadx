-- Own booking pages: meeting types, and bookings the database itself keeps from overlapping.
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE IF NOT EXISTS public.leadx_booking_types (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
  settings jsonb NOT NULL DEFAULT '{}',
  active boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_booking_types_tenant ON public.leadx_booking_types(tenant_id, created_at);

-- One row per host of a meeting; rows of one meeting share ref.
CREATE TABLE IF NOT EXISTS public.leadx_bookings (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
  type_id uuid NOT NULL REFERENCES public.leadx_booking_types(id) ON DELETE CASCADE,
  ref uuid NOT NULL,
  host text NOT NULL,
  starts_at timestamptz NOT NULL,
  ends_at timestamptz NOT NULL,
  guest_name text NOT NULL,
  guest_email text NOT NULL,
  guest_tz text NOT NULL DEFAULT 'UTC',
  answers jsonb NOT NULL DEFAULT '{}',
  status text NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed','cancelled','no_show')),
  external jsonb NOT NULL DEFAULT '{}',
  reminded text[] NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK (ends_at > starts_at),
  CONSTRAINT leadx_bookings_no_overlap EXCLUDE USING gist (tenant_id WITH =, host WITH =, tstzrange(starts_at, ends_at) WITH &&) WHERE (status = 'confirmed')
);
CREATE INDEX IF NOT EXISTS idx_bookings_tenant_start ON public.leadx_bookings(tenant_id, starts_at);
CREATE INDEX IF NOT EXISTS idx_bookings_ref ON public.leadx_bookings(ref);

ALTER TABLE public.leadx_booking_types ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.leadx_bookings ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.leadx_booking_types, public.leadx_bookings FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.leadx_booking_types, public.leadx_bookings TO service_role;
