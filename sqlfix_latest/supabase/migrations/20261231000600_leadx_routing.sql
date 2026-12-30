-- Routing rules for new leads, a summary email schedule, and custom fields on leads.
ALTER TABLE public.tenants
  ADD COLUMN IF NOT EXISTS routing_rules jsonb NOT NULL DEFAULT '[]',
  ADD COLUMN IF NOT EXISTS digest_frequency text NOT NULL DEFAULT 'off' CHECK (digest_frequency IN ('off','daily','weekly')),
  ADD COLUMN IF NOT EXISTS digest_sent_at timestamptz;

ALTER TABLE public.custom_field_defs DROP CONSTRAINT IF EXISTS custom_field_defs_entity_type_check;
ALTER TABLE public.custom_field_defs ADD CONSTRAINT custom_field_defs_entity_type_check CHECK (entity_type IN ('company','contact','deal','lead'));

-- A rule: {"state","city","trade","source","tier","to":[emails],"max_open":n,"backup":email}. First matching rule wins.
CREATE OR REPLACE FUNCTION public.leadx_route_new_leads()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  t record;
  rule jsonb;
  v_ids uuid[];
  v_people text[];
BEGIN
  FOR t IN SELECT DISTINCT x.id, x.routing_rules FROM new_rows n JOIN tenants x ON x.id = n.tenant_id
            WHERE jsonb_array_length(x.routing_rules) > 0 LOOP
    FOR rule IN SELECT value FROM jsonb_array_elements(t.routing_rules) LOOP
      SELECT array_agg(a.id) INTO v_ids
        FROM new_rows n JOIN lead_assignments a ON a.id = n.id JOIN leads_global g ON g.id = a.lead_id
       WHERE a.tenant_id = t.id AND COALESCE(a.assigned_to, '') = ''
         AND (COALESCE(rule->>'state', '') = '' OR lower(g.state) = lower(rule->>'state'))
         AND (COALESCE(rule->>'city', '') = '' OR lower(g.city) = lower(rule->>'city'))
         AND (COALESCE(rule->>'trade', '') = '' OR position(lower(rule->>'trade') IN lower(COALESCE(g.category, a.vertical, ''))) > 0)
         AND (COALESCE(rule->>'source', '') = '' OR lower(g.source) = lower(rule->>'source'))
         AND (COALESCE(rule->>'tier', '') = '' OR a.tier = rule->>'tier');
      CONTINUE WHEN v_ids IS NULL;
      SELECT array_agg(DISTINCT lower(m.email)) INTO v_people FROM tenant_members m
       WHERE m.tenant_id = t.id AND m.status = 'active' AND m.role <> 'viewer'
         AND lower(m.email) IN (SELECT lower(value) FROM jsonb_array_elements_text(COALESCE(rule->'to', '[]')));
      IF v_people IS NOT NULL THEN
        WITH room AS (
          SELECT p AS email, CASE WHEN COALESCE((rule->>'max_open')::int, 0) > 0
                   THEN (rule->>'max_open')::int - (SELECT count(*) FROM lead_assignments o WHERE o.tenant_id = t.id AND o.assigned_to = p
                                                      AND COALESCE(o.stage_slug, '') NOT IN ('won','lost'))
                   ELSE cardinality(v_ids) END AS free
            FROM unnest(v_people) p),
        turns AS (
          SELECT email, row_number() OVER (ORDER BY s, email) AS k
            FROM room, LATERAL generate_series(1, LEAST(GREATEST(free, 0), cardinality(v_ids) / cardinality(v_people) + 1)::int) s),
        picked AS (
          SELECT id, row_number() OVER (ORDER BY tier NULLS LAST, id) AS k FROM lead_assignments WHERE id = ANY (v_ids))
        UPDATE lead_assignments a SET assigned_to = turns.email FROM picked JOIN turns USING (k) WHERE a.id = picked.id;
      END IF;
      IF COALESCE(rule->>'backup', '') <> '' THEN
        UPDATE lead_assignments a SET assigned_to = lower(rule->>'backup')
         WHERE a.id = ANY (v_ids) AND COALESCE(a.assigned_to, '') = ''
           AND EXISTS (SELECT 1 FROM tenant_members m WHERE m.tenant_id = t.id AND m.status = 'active' AND lower(m.email) = lower(rule->>'backup'));
      END IF;
    END LOOP;
  END LOOP;
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS trg_assign_by_rule ON public.lead_assignments;  -- runs before trg_assign_in_turn: triggers fire by name
CREATE TRIGGER trg_assign_by_rule AFTER INSERT ON public.lead_assignments
  REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION public.leadx_route_new_leads();

-- Taking turns must leave alone what a rule has just given out.
CREATE OR REPLACE FUNCTION public.leadx_assign_in_turn()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  t record;
  v_people text[];
  v_turn integer;
BEGIN
  FOR t IN SELECT a.tenant_id, count(*)::int AS amount FROM new_rows n JOIN lead_assignments a ON a.id = n.id
             JOIN tenants x ON x.id = a.tenant_id AND x.assign_in_turn
            WHERE COALESCE(a.assigned_to, '') = '' GROUP BY a.tenant_id ORDER BY a.tenant_id LOOP
    SELECT array_agg(DISTINCT lower(email)) INTO v_people FROM tenant_members
     WHERE tenant_id = t.tenant_id AND status = 'active' AND role <> 'viewer' AND COALESCE(email, '') <> '';
    CONTINUE WHEN v_people IS NULL;
    UPDATE tenants SET assign_turn = (assign_turn + t.amount) % 1000000 WHERE id = t.tenant_id RETURNING assign_turn INTO v_turn;
    v_turn := v_turn - t.amount + 1000000;
    WITH r AS (SELECT a.id, (row_number() OVER (ORDER BY a.tier NULLS LAST, a.id) - 1)::int AS k FROM new_rows n JOIN lead_assignments a ON a.id = n.id
                WHERE a.tenant_id = t.tenant_id AND COALESCE(a.assigned_to, '') = '')
    UPDATE lead_assignments a SET assigned_to = v_people[1 + (v_turn + r.k) % array_length(v_people, 1)] FROM r WHERE a.id = r.id;
  END LOOP;
  RETURN NULL;
END $$;

REVOKE ALL ON FUNCTION public.leadx_route_new_leads(), public.leadx_assign_in_turn() FROM PUBLIC, anon, authenticated;
NOTIFY pgrst, 'reload schema';
