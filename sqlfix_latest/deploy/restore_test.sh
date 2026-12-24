#!/usr/bin/env bash
# Proves that a backup can be restored: loads it into an empty database and counts the rows.
#   deploy/restore_test.sh /var/backups/leadx/leadx-20270101T021500Z.dump postgres://postgres@127.0.0.1:5432/restore_test
# The target must be empty and is never the live database.
set -euo pipefail
dump="${1:?backup file}"; target="${2:?address of an EMPTY test database}"
q() { psql "$target" -v ON_ERROR_STOP=1 -Atqc "$1"; }
[ "$(q "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')")" = 0 ] || { echo "The target is not empty. Nothing was changed."; exit 1; }
for role in anon authenticated service_role; do q "DO \$\$ BEGIN CREATE ROLE $role NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END \$\$"; done
messages="$(pg_restore --no-owner --no-privileges --dbname="$target" "$dump" 2>&1 || true)"
# Extensions of Supabase can be missing in the test database. Missing rows are always a failure.
failed="$(grep -c "COPY failed\|TABLE DATA" <<<"$messages" || true)"
echo "tables with data: $(pg_restore --list "$dump" | grep -c "TABLE DATA" || true), failed: $failed, other messages: $(grep -c "error:" <<<"$messages" || true)"
for t in tenants tenant_members leads_global lead_assignments usage_log bulk_orders; do echo "$t: $(q "SELECT count(*) FROM public.$t")"; done
if [ "$failed" != 0 ] || [ "$(q "SELECT count(*) FROM public.tenants")" = 0 ]; then head -20 <<<"$messages"; echo "RESTORE FAILED"; exit 1; fi
echo "RESTORE OK"
