# LeadX migration lineage

The executable database source of truth is `supabase/migrations/`, containing **79 ordered migrations**. `SUPABASE_FULL_MIGRATION.sql` is the clean-install mirror of that same chain. Apply one path only: Supabase CLI migrations or the root mirror, never both.

Legacy SQL patches are retained only as historical/source material and are not a current install path. Existing tables, statuses, rows, and RLS boundaries are preserved by the additive 16.0 data-plane migrations.

The current durable, data-plane, and product-state tail is eighteen ordered migrations:

- `20261001000800_leadx_15_9_durable_job_accounting.sql` — durable job identity, reservation, and prepare RPC.
- `20261001000900_leadx_15_10_durable_handoff.sql` — terminal settlement, replay-safe finish, and explicit reopen.
- `20261001000950_leadx_16_durable_task_recovery.sql` — additive leases, attempt history, quota settlement identity, and worker capability evidence.
- `20261001001000_leadx_16_migration_preflight.sql` — service-role preflight/reporting before provider work.
- `20261001001100_leadx_16_canonical_data_plane.sql` — account, location, person, contact-method, title, buying-group, evidence, freshness, consent, and suppression projections.
- `20261001001150_leadx_task4_approval_scheduling.sql` — approval CAS, durable automation execution, and sequence transition scheduling.
- `20261001001200_leadx_16_verification_quality.sql` — canonical contact states, verification/bounce history, quality decisions, and idempotent replacement requests.
- `20261001001300_leadx_16_delivery_outbox.sql` — additive outbox state, stable event identity, attempts, replay, and reconciliation.
- `20261001001400_leadx_16_economic_ledger.sql` — immutable exact-once provider/usage/credit/refund/replacement/Stripe ledger support and reconciliation views.
- `20261020001500_leadx_exclusivity_learning_quota.sql` — explicit offer-category exclusivity and quota/learning state.
- `20261020001600_leadx_21_realtime_capture.sql` — tenant-safe event capture and private realtime topics.
- `20261020001700_leadx_5_tenant_scope_hardening.sql` — additive tenant scope and security checks.
- `20261025000100_leadx_scoped_work_transitions.sql` — explicit scoped row locks, terminal transitions, lease/retry cleanup, and existing accounting settlement reuse.
- `20261025000200_leadx_scoped_work_operation_ledger.sql` — stable scoped-reset operation ledger, replay/conflict handling, and sanitized admin audit event.
- `20261025000300_leadx_task8_stage_accounting.sql` — additive stage accounting and idempotency support.
- `20261028000400_leadx_delivery_timestamp_semantics.sql` — delivery timestamp semantics.
- `20261029000500_leadx_pipeline_run_cancelled_status.sql` — additive cancelled terminal status.
- `20261030000600_leadx_product_state_authority.sql` — additive versioned billing snapshots, payment-method state, support-ticket lifecycle projection, explicit target metric, and reconciliation visibility.
- `20261117000100_leadx_tenant_settings.sql` — adds the `tenants.settings` jsonb column that feature flags, exclusive-lead entitlement and client discovery requests already read.

`MIGRATION_POLICY.md`, `SETUP.md`, and `docs/LEADX_16_DATA_PLANE_RUNBOOK.md` describe the same 41-file lineage. No migration renumbering or destructive repair is permitted.
- `20261117000200_leadx_jobs_singleton_kinds.sql` — narrows the per-tenant single-flight job index to cron/scheduler kinds and `pipeline.run`; other kinds (agent.run, csv.import, email.bulk) may queue concurrently. Rollback: `DROP INDEX jobs_active_singleton_kind_tenant_idx; CREATE UNIQUE INDEX jobs_active_unique_kind_tenant_idx ON jobs(kind, tenant_id) WHERE status IN ('queued','running');` (fails if duplicate active rows exist; cancel them first).
- `20261117000300_leadx_webhook_signing_secret.sql` — adds `outbound_webhooks.signing_secret`; new webhooks get a per-webhook secret and timestamped `x-leadx-signature-v2` deliveries.
- `20261117000400_leadx_workflow_runs_fk.sql` — `workflow_runs.workflow_id` now references `workflow_definitions` (it pointed at legacy `workflow_rules`, so every custom automation failed).
- `20261117000500_leadx_agent_missions_graph_count.sql` — allows task-first GTM missions (graph size is profile-specific, not always 30).
- `20261118000100_leadx_email_format_guard.sql` — NOT VALID CHECK constraints so a URL, handle or image filename can never be stored in `email`.
- `20261224000100_leadx_bulk_orders.sql` — adds `bulk_orders` and `bulk_order_items`, the functions `leadx_bulk_deliver`, `leadx_bulk_receipt` and `leadx_export_leads`, and a quiet switch in `leadx_capture_event` so a part of 500 leads sends one live update. No existing table or row changes.
- `20261224000200_leadx_share_leads.sql` — adds the function `leadx_share_leads`. No table or row changes until a customer presses the button.
- `20261224000300_leadx_data_source_keys.sql` — widens the allowed provider names of `api_key_pool`. No row changes.
- `20261224000400_leadx_ab_and_booking.sql` — adds `email_sequence_steps.subject_b` and `tenant_email_settings.booking_url`, both empty.
- `20261224000500_leadx_key_caps.sql` — adds monthly cap, month counter and cost per call to `api_key_pool`, and allows Outscraper and DataForSEO keys.
- `20261224000600_leadx_close_open_functions.sql` — the dashboard and default-stage functions can be run by the server only.
- `20261224000700_leadx_scale_and_api.sql` — fair job claim, customer API keys, job archive, optional shared-lead limit and the customer health query. Additive.
- `20261225000100_leadx_two_quotas.sql` — list and verified quotas, agency quota minus what clients got, bad-lead credit. Existing limits stay.
- `20261225000200_leadx_razorpay_lead_packs.sql` — Razorpay ids, opened payment pages, lead packs and extra leads that carry over. Additive.
- `20261225000300_leadx_automatic_leads.sql` — automatic leads per customer, at most 5 customers per business, least-sold first, new leads to teammates in turn. Additive; sets the shared-lead limit to 5 where none was set.
- `20261225000400_leadx_shared_clock.sql` — one clock for all workers, so timed jobs run once per interval; leftover candidates of completed orders are deleted and counted.
- `20261226000100_leadx_support_and_launch.sql` — records of read-only support views; customer health also shows signup, first lead, paying and provider cost.
- `20261226000200_leadx_index_cleanup.sql` — removes two indexes of `20261225000300` that already existed under other names; fixed search path for `leadx_extra_used`. No data is touched.
- `20261227000100_leadx_lead_bank.sql` — lead bank and reuse rules (3 per seller category, 3 in 90 days, 14 days between sales, 12 in total), leftovers saved, orders filled from the bank, bank statistics. Additive; raises a shared-lead limit of 5 to 12.
- `20261228000100_leadx_crypto_payments.sql` — crypto payments and paid-until date, applied once in the database; an agency client that paid with crypto has its own quota. Additive.
- `20261229000100_leadx_starter_verified_300.sql` — raises the verified limit of Starter workspaces from 100 to 300, and a waiting change to Starter as well. Other limits and agency clients that use the agency's quota stay as they are.
- `20261229000200_leadx_export_people.sql` — the lead export also returns the owner's title, the team named on the website and an unverified address guess. Replaces one function; no table changes.
- `20261230000100_leadx_three_levels.sql` — three price levels: a third monthly quota (proven leads) with packs, credits and one month of carry-over, first from the month after this migration; the plan `proven`; the choice per audience (`icp_profiles.require_need`, off for every existing audience); a Cal.com booking is stored once. Additive; checks existing rows after its first part is committed, and can be run again; replaces quota functions, three of them with one more optional parameter. Does not lower an existing limit.
- `20261231000100_leadx_bank_area_trade.sql` — saved leads are shared across a city's sub-areas and every spelling of a trade. Replaces one function with two more optional parameters; no table or row changes. The app needs it.
- `20261231000200_leadx_areas.sql` — a new table for city boundaries already looked up; only the service role can use it. Additive.
- `20261231000300_leadx_order_progress.sql` — order search progress column, sources in the order receipt. Additive.
- `20261231000400_leadx_connectors_write.sql` — more data providers in the key pool, a write permission on customer API keys. Additive.
- `20261231000500_leadx_booking.sql` — meeting types and bookings for our own booking pages; the database refuses overlapping confirmed meetings per host. Additive.
- `20261231000600_leadx_routing.sql` — routing rules for new leads, summary email schedule, lead custom fields. Additive.
- `20261231000700_leadx_email.sql` — sequence steps limited to matching leads. Additive.
- `20261231000800_leadx_growth.sql` — referral columns and area counts for public pages. Additive.
- `20261231000900_leadx_booking_confirm.sql` — bookings can wait for the guest's confirmation; calendar and form links can be replaced. Additive.
