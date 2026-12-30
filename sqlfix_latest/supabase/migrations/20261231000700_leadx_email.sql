-- A follow-up can be limited to leads that match, so one sequence can say different things to different businesses.
ALTER TABLE public.email_sequence_steps
  ADD COLUMN IF NOT EXISTS only_if text CHECK (only_if IN ('has_website','no_website','low_rating','few_reviews'));
NOTIFY pgrst, 'reload schema';
