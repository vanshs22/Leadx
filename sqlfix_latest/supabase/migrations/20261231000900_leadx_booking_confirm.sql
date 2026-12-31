-- A public booking waits for the guest to confirm it by mail, and holds its time while it waits.
-- The calendar address and website form link of a workspace can each be replaced.
-- Adds only: no row is changed or removed.
ALTER TABLE public.leadx_bookings DROP CONSTRAINT IF EXISTS leadx_bookings_status_check;
ALTER TABLE public.leadx_bookings ADD CONSTRAINT leadx_bookings_status_check CHECK (status IN ('pending','confirmed','cancelled','no_show'));
ALTER TABLE public.leadx_bookings DROP CONSTRAINT IF EXISTS leadx_bookings_no_overlap;
ALTER TABLE public.leadx_bookings ADD CONSTRAINT leadx_bookings_no_overlap
  EXCLUDE USING gist (tenant_id WITH =, host WITH =, tstzrange(starts_at, ends_at) WITH &&) WHERE (status IN ('confirmed','pending'));

ALTER TABLE public.tenants ADD COLUMN IF NOT EXISTS booking_feed_version integer NOT NULL DEFAULT 0;
ALTER TABLE public.tenants ADD COLUMN IF NOT EXISTS form_link_version integer NOT NULL DEFAULT 0;
