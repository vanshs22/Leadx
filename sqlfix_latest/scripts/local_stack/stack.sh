#!/usr/bin/env bash
# Local, throwaway test stack: Postgres 16 + PostgREST + LeadX API, then runs "$@" and tears everything down.
#   TOOLS=/path/to/tools PG_BIN=... POSTGREST=... scripts/local_stack/stack.sh python scripts/local_stack/e2e.py
# Test-only: uses fixed local secrets and a shim for Supabase auth/realtime. Never point at production.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(cd "$HERE/../.." && pwd)"
TOOLS="${TOOLS:-/projects/sandbox/.tools}"; PB="${PG_BIN:-$TOOLS/pgenv/bin}"; PGREST="${POSTGREST:-$TOOLS/postgrest}"
# Ports stay below 32768: above it Linux gives them to outgoing connections. STACK=1, 2, ... runs another complete stack beside the first one, with its own ports, database files and logs.
N="${STACK:-0}"; if [ "$N" != 0 ]; then TOOLS="$TOOLS/stack$N"; mkdir -p "$TOOLS"; fi
PY="${PY:-python3}"; PGPORT="${PGPORT:-$((24329 - N * 100))}"; RESTPORT="${RESTPORT:-$((24331 - N * 100))}"; APIPORT="${APIPORT:-$((18000 + N * 10))}"; GWPORT="${GWPORT:-$((24330 - N * 100))}"
export PGPORT VALPORT=$((24340 - N * 100)) STRIPEPORT=$((24360 - N * 100)) RZPPORT=$((24361 - N * 100)) NPPORT=$((24362 - N * 100)) RESENDPORT=$((24363 - N * 100)) PAGEPORT=$((18350 + N)) SESPORT=$((24364 - N * 100))
export RESEND_API_KEY=re_local_fake RESEND_FROM="Acelune <no-reply@leadx.test>" RESEND_API_BASE=http://127.0.0.1:$RESENDPORT
# Customers' own sending domains: a fake SES, and DNS answers from a file the tests write.
export AWS_ACCESS_KEY_ID=AKIALOCALFAKE AWS_SECRET_ACCESS_KEY=local-fake AWS_REGION=us-east-1 AWS_ENDPOINT_URL_SESV2=http://127.0.0.1:$SESPORT AWS_ENDPOINT_URL_STS=http://127.0.0.1:$SESPORT
export SES_CONFIGURATION_SET=leadx REPLY_DOMAIN=reply.leadx.test SES_SNS_TOPIC_ARN=arn:aws:sns:us-east-1:123456789012:leadx SES_API_BASE=http://127.0.0.1:$SESPORT
RUNAS=(); [ "$(id -u)" = 0 ] && RUNAS=(setpriv --reuid=65534 --regid=65534 --clear-groups env HOME=/tmp)
export JWT_SECRET="${JWT_SECRET:-local-test-jwt-secret-0123456789abcdef0123456789}"
PSQL=("$PB/psql" -h 127.0.0.1 -p "$PGPORT" -U postgres -q -v ON_ERROR_STOP=1)
cleanup() { for p in "${API_PID:-}" "${REST_PID:-}" "${GW_PID:-}" "${VAL_PID:-}" "${STRIPE_PID:-}" "${RZP_PID:-}" "${NP_PID:-}" "${RESEND_PID:-}" "${SES_PID:-}" "${WORKER_PID:-}" "${PORTAL_PID:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null; done
  "${RUNAS[@]}" "$PB/pg_ctl" -D "$TOOLS/pgdata" stop -m fast >/dev/null 2>&1; }
trap cleanup EXIT
rm -f "$TOOLS/pgdata/postmaster.pid"; mkdir -p "$TOOLS/pglog"
if [ ! -e "$TOOLS/pgdata" ]; then
  mkdir "$TOOLS/pgdata"; [ "$(id -u)" = 0 ] && chown 65534:65534 "$TOOLS/pgdata" "$TOOLS/pglog"
  "${RUNAS[@]}" "$PB/initdb" -D "$TOOLS/pgdata" -U postgres -A trust -E UTF8 --locale=C >"$TOOLS/initdb.log" 2>&1 || { echo "initdb failed"; cat "$TOOLS/initdb.log"; exit 1; }
fi
"${RUNAS[@]}" "$PB/pg_ctl" -D "$TOOLS/pgdata" -o "-p $PGPORT -k $TOOLS/pglog -c listen_addresses=127.0.0.1 -c max_connections=300 -c fsync=off" -l "$TOOLS/pglog/pg.log" -w start >/dev/null || { echo "postgres failed"; exit 1; }
if [ "${FRESH_DB:-1}" = 1 ]; then
  "${PSQL[@]}" -c "drop database if exists leadx_e2e" -c "create database leadx_e2e encoding 'UTF8' template template0 lc_collate 'C' lc_ctype 'C'" >/dev/null
  "${PSQL[@]}" -d leadx_e2e -f "$HERE/supabase_shim.sql" >/dev/null 2>&1
  for f in "$ROOT"/supabase/migrations/*.sql; do "${PSQL[@]}" -d leadx_e2e -f "$f" >/dev/null 2>"$TOOLS/mig.err" || { echo "migration failed: $f"; cat "$TOOLS/mig.err"; exit 1; }; done
fi
export SERVICE_JWT="$("$PY" "$HERE/mkjwt.py" "$JWT_SECRET" role=service_role iss=supabase)"
PGRST_DB_URI="postgres://authenticator:authenticator@127.0.0.1:$PGPORT/leadx_e2e" PGRST_DB_SCHEMAS=public PGRST_DB_ANON_ROLE=anon \
  PGRST_JWT_SECRET="$JWT_SECRET" PGRST_SERVER_PORT="$RESTPORT" PGRST_DB_POOL=30 PGRST_DB_MAX_ROWS=100000 "$PGREST" >"$TOOLS/postgrest.log" 2>&1 &
REST_PID=$!
SUPABASE_PUBLIC_URL="http://127.0.0.1:$GWPORT" PORTAL_URL="http://127.0.0.1:${PORTALPORT:-3000}" "$PY" "$HERE/gateway.py" "$GWPORT" "$RESTPORT" >"$TOOLS/gw.log" 2>&1 &
GW_PID=$!
if [ "${PLACES_FIXTURE:-0}" = 1 ]; then  # a small fixed copy of the open business data instead of the real one
  export LEADX_DNS_FIXTURE="$TOOLS/dns.json"; echo "{}" >"$LEADX_DNS_FIXTURE"
  export LEADX_FREE_SOURCES="${LEADX_FREE_SOURCES:-none}"  # a fixture run must not read other live sources either
  export LEADX_REGISTERS="${LEADX_REGISTERS:-0}"  # nor the live state registers
  export LEADX_AREA_SHAPES="${LEADX_AREA_SHAPES:-0}"  # nor ask the live geocoder for a city's boundary
  export OVERTURE_RELEASE=2000-01-01.0 LEADX_PLACES_DIR="$TOOLS/places"; "$PY" "$HERE/make_places.py" "$LEADX_PLACES_DIR" "$OVERTURE_RELEASE" || exit 1
fi
"$PY" "$HERE/test_email_validator.py" "$VALPORT" >"$TOOLS/validator.log" 2>&1 &
VAL_PID=$!
"$PY" "$HERE/fake_stripe.py" "$STRIPEPORT" >"$TOOLS/stripe.log" 2>&1 &
STRIPE_PID=$!
"$PY" "$HERE/fake_razorpay.py" "$RZPPORT" >"$TOOLS/razorpay.log" 2>&1 &
RZP_PID=$!
"$PY" "$HERE/fake_nowpayments.py" "$NPPORT" >"$TOOLS/nowpayments.log" 2>&1 &
NP_PID=$!
"$PY" "$HERE/fake_resend.py" "$RESENDPORT" >"$TOOLS/resend.log" 2>&1 &
RESEND_PID=$!
"$PY" "$HERE/fake_ses.py" "$SESPORT" >"$TOOLS/ses.log" 2>&1 &
SES_PID=$!
for i in $(seq 1 40); do curl -sf "http://127.0.0.1:$RESTPORT/" -H "apikey: $SERVICE_JWT" >/dev/null && break; sleep 0.5; done
export NOWPAYMENTS_API_KEY=np_test_local NOWPAYMENTS_IPN_SECRET=np_ipn_local NOWPAYMENTS_API_BASE=http://127.0.0.1:$NPPORT RAZORPAY_KEY_ID=rzp_test_local RAZORPAY_KEY_SECRET=local_fake RAZORPAY_WEBHOOK_SECRET=rzp_whsec_local RAZORPAY_API_BASE=http://127.0.0.1:$RZPPORT RAZORPAY_PLAN_STARTER_MONTHLY=plan_starter_m RAZORPAY_PLAN_GROWTH_MONTHLY=plan_growth_m RAZORPAY_PLAN_PROVEN_MONTHLY=plan_proven_m RAZORPAY_PLAN_AGENCY_MONTHLY=plan_agency_m \
  STRIPE_SECRET_KEY=sk_test_local_fake STRIPE_WEBHOOK_SECRET=whsec_local_fake STRIPE_API_BASE=http://127.0.0.1:$STRIPEPORT STRIPE_PRICE_STARTER_MONTHLY=price_starter_m STRIPE_PRICE_GROWTH_MONTHLY=price_growth_m STRIPE_PRICE_GROWTH_ANNUAL=price_growth_a STRIPE_PRICE_PROVEN_MONTHLY=price_proven_m STRIPE_PRICE_AGENCY_MONTHLY=price_agency_m CORS_ORIGINS="http://127.0.0.1:${PORTALPORT:-3000},http://localhost:${PORTALPORT:-3000}" LEADX_EMAIL_VALIDATOR_URL="http://127.0.0.1:$VALPORT/" LEADX_SMTP_PROBE=0 ALLOW_PRIVATE_OUTBOUND=1 LEADX_DEBUG_TRACEBACKS=1 ENVIRONMENT=development SUPABASE_URL="http://127.0.0.1:$GWPORT" SUPABASE_SERVICE_KEY="$SERVICE_JWT" SUPABASE_ANON_KEY="$SERVICE_JWT" \
  SUPABASE_JWT_SECRET="$JWT_SECRET" LEAD_ENGINE_SERVICE_KEY="local-engine-service-key-0123456789abcdef" UNSUBSCRIBE_SECRET="local-unsubscribe-secret-0123456789abcdef" API_URL="http://127.0.0.1:$APIPORT" PGPORT TOOLS PB
if [ "${WITH_SEARXNG:-0}" = 1 ]; then  # optional self-hosted SearXNG (see README); discovery falls back to Serper when unset
  ("$TOOLS/sx_run.sh" >"$TOOLS/searxng.out" 2>&1 </dev/null) &
  export SEARXNG_URL="http://127.0.0.1:${SEARXNG_PORT:-18888}"
  for i in $(seq 1 60); do curl -sf "$SEARXNG_URL/search?q=ping&format=json" >/dev/null && break; sleep 1; done
fi
(cd "$ROOT" && exec "$PY" -m uvicorn app.app_service:app --host 0.0.0.0 --port "$APIPORT" --log-level warning >"$TOOLS/api.log" 2>&1 </dev/null) &
API_PID=$!
if [ "${WITH_WORKER:-1}" = 1 ]; then  # bulk_e2e.py starts its own worker with a fixed source; a second one would take its jobs
  (cd "$ROOT" && exec "$PY" -m app.worker --concurrency "${WORKER_CONCURRENCY:-4}" >"$TOOLS/worker.log" 2>&1 </dev/null) &
  WORKER_PID=$!
fi
if [ "${WITH_PORTAL:-0}" = 1 ]; then
  ANON_JWT="$("$PY" "$HERE/mkjwt.py" "$JWT_SECRET" role=anon iss=supabase)"
  PORTAL="$ROOT/lead-crm-portal"; export PORTAL_URL="http://127.0.0.1:${PORTALPORT:-3000}"
  if [ "${REBUILD_PORTAL:-1}" = 1 ]; then  # NEXT_PUBLIC_* values are inlined at build time
    (cd "$PORTAL" && NEXT_PUBLIC_SUPABASE_URL="$SUPABASE_URL" NEXT_PUBLIC_SUPABASE_ANON_KEY="$ANON_JWT" API_UPSTREAM="http://127.0.0.2:$APIPORT" NEXT_TELEMETRY_DISABLED=1 npx next build >"$TOOLS/portal-build.log" 2>&1) || { echo "portal build failed"; tail -20 "$TOOLS/portal-build.log"; exit 1; }
  fi
  (cd "$PORTAL" && NEXT_PUBLIC_SUPABASE_URL="$SUPABASE_URL" NEXT_PUBLIC_SUPABASE_ANON_KEY="$ANON_JWT" API_UPSTREAM="http://127.0.0.2:$APIPORT" exec node_modules/.bin/next start -p "${PORTALPORT:-3000}" >"$TOOLS/portal.log" 2>&1 </dev/null) &
  PORTAL_PID=$!
  for i in $(seq 1 60); do curl -sf "$PORTAL_URL/login" >/dev/null && break; sleep 0.5; done
fi
for i in $(seq 1 60); do curl -sf "$API_URL/health" >/dev/null && break; sleep 0.5; done
cd "$ROOT" && "$@"; RC=$?
echo "--- api.log (tail)"; tail -n 15 "$TOOLS/api.log" | cut -c1-240
exit $RC
