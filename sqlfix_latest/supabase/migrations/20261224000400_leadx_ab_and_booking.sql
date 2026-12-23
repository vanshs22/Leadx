-- A second subject line per sequence step (A/B test), and each customer's booking link for {{booking_link}}.
ALTER TABLE public.email_sequence_steps ADD COLUMN IF NOT EXISTS subject_b text;
ALTER TABLE public.tenant_email_settings ADD COLUMN IF NOT EXISTS booking_url text;
