-- Load test for a throwaway local database with all database files applied. Never run on a real one.
--   psql -d <db> -v ON_ERROR_STOP=1 -f scripts/local_stack/load_test.sql
\timing off
INSERT INTO tenants (id, name, leads_per_month_limit)
SELECT md5('load' || n)::uuid, 'load ' || n, 60000 FROM generate_series(1, 1500) n ON CONFLICT DO NOTHING;

INSERT INTO bulk_orders (id, tenant_id, idempotency_key, vertical, country, requested, status, source_done)
SELECT md5('order' || n)::uuid, md5('load' || n)::uuid, 'load-' || n, 'dentist', 'US', CASE n WHEN 1 THEN 50000 ELSE 5000 END, 'delivering', true
  FROM generate_series(1, 6) n ON CONFLICT DO NOTHING;

INSERT INTO bulk_order_items (order_id, source_id, seq, lead)
SELECT md5('order' || o)::uuid, o || '-' || i, i,
       jsonb_build_object('name', 'Biz ' || o || '-' || i, 'fingerprint', md5(o || '-' || i), 'phone_normalized', (2000000000 + o * 1000000 + i)::text,
                          'website_domain', 'b' || o || '-' || i || '.test', 'website', 'https://b' || o || '-' || i || '.test',
                          'city', 'Austin', 'source', 'load', 'tier', 'B', 'score', 60)
  FROM generate_series(1, 6) o, LATERAL generate_series(1, CASE o WHEN 1 THEN 50000 ELSE 5000 END) i ON CONFLICT DO NOTHING;

-- Deliver the six orders in turn, 500 at a time, the way the worker does.
CREATE TEMP TABLE batch (order_n int, ms numeric);
DO $$
DECLARE o int; r jsonb; t0 timestamptz; more boolean := true;
BEGIN
  WHILE more LOOP
    more := false;
    FOR o IN 1..6 LOOP
      t0 := clock_timestamp();
      r := leadx_bulk_deliver(md5('order' || o)::uuid, 500);
      IF COALESCE((r->>'new')::int, 0) > 0 THEN
        INSERT INTO batch VALUES (o, extract(epoch FROM clock_timestamp() - t0) * 1000); more := true;
      END IF;
      COMMIT;
    END LOOP;
  END LOOP;
END $$;
SELECT 'delivered', requested, delivered, status FROM bulk_orders WHERE idempotency_key LIKE 'load-%' ORDER BY requested DESC, idempotency_key;
SELECT 'batch ms: median, worst, total seconds', round(percentile_cont(0.5) WITHIN GROUP (ORDER BY ms)::numeric), round(max(ms)), round(sum(ms) / 1000) FROM batch;

-- Fair queue: customer 1 queues 2,000 jobs first, five others queue 2 each. Who gets the first 8 workers?
INSERT INTO jobs (tenant_id, kind, payload, status, created_at)
SELECT md5('load1')::uuid, 'load.test', '{}', 'queued', now() - interval '1 hour' FROM generate_series(1, 2000);
INSERT INTO jobs (tenant_id, kind, payload, status)
SELECT md5('load' || n)::uuid, 'load.test', '{}', 'queued' FROM generate_series(2, 6) n, generate_series(1, 2);
SELECT 'first 8 claims, distinct customers', count(DISTINCT c.tenant_id) FROM generate_series(1, 8) n, LATERAL leadx_claim_next_job('w' || n, ARRAY['load.test']) c;
\timing on
SELECT 'claim' FROM leadx_claim_next_job('w9', ARRAY['load.test']) LIMIT 1;
SELECT 'first page of 100 from 50,000', jsonb_array_length(leadx_export_leads(md5('load1')::uuid, NULL, 100));
SELECT 'a page of 5,000 from 50,000', jsonb_array_length(leadx_export_leads(md5('load1')::uuid, NULL, 5000));
SELECT 'count of 50,000', count(*) FROM lead_assignments WHERE tenant_id = md5('load1')::uuid;
SELECT 'newest 50 of 50,000', count(*) FROM (SELECT id FROM lead_assignments WHERE tenant_id = md5('load1')::uuid ORDER BY delivered_at DESC LIMIT 50) x;
SELECT 'customer health, 1,500 customers', jsonb_array_length(leadx_customer_health(5000));
