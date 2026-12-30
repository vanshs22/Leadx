#!/usr/bin/env bash
# Writes the production settings file once: secrets are generated, images are pinned, your keys stay blank.
#   sudo deploy/setup_env.sh [/etc/leadx/production.env] [acelune.com]
# It never overwrites a file that exists: its secrets protect saved data and links already sent.
set -euo pipefail
file="${1:-/etc/leadx/production.env}"
host="${2:-acelune.com}"
[ ! -e "$file" ] || { echo "$file already exists. Nothing was changed."; exit 1; }
pin() {  # image:tag -> image@sha256:... (the list digest, so it works on ARM and x86)
  local digest
  digest="$(docker buildx imagetools inspect "$1" --format '{{.Manifest.Digest}}')"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "Could not read the digest of $1" >&2; return 1; }
  printf '%s@%s' "${1%%:*}" "$digest"
}
secret() { openssl rand -hex 32; }
python_image="$(pin python:3.12-slim-bookworm)"
node_image="$(pin node:22-alpine)"
proxy_image="$(pin caddy:2)"
redis_image="$(pin redis:7-alpine)"
search_image="$(pin searxng/searxng:latest)"
mkdir -p "$(dirname "$file")"
umask 077
cat > "$file" <<SETTINGS
# --- Made by deploy/setup_env.sh. Keep a safe copy: losing these secrets breaks saved keys and sent links. ---
LEADX_PYTHON_BASE_IMAGE=$python_image
# Docker Compose asks for this even though the service it belongs to is switched off.
LEADX_SCRAPER_BASE_IMAGE=$python_image
LEADX_NODE_BASE_IMAGE=$node_image
LEADX_PROXY_IMAGE=$proxy_image
LEADX_REDIS_IMAGE=$redis_image
LEADX_SEARXNG_IMAGE=$search_image
# The free search service on this server. Leave SEARXNG_URL empty to search with Serper only.
SEARXNG_URL=http://searxng:8080
SEARXNG_SECRET=$(secret)
REDIS_PASSWORD=$(secret)
LEADX_REDIS_NAMESPACE=acelune
WORKER_ID=acelune
UNSUBSCRIBE_SECRET=$(secret)
REPORT_LINK_SECRET=$(secret)
INTEGRATION_OAUTH_STATE_SECRET=$(secret)
DELIVERY_CONFIG_KEY=$(secret)
LEAD_ENGINE_SERVICE_KEY=$(secret)
LEADX_PUBLIC_HOST=$host
NEXT_PUBLIC_APP_URL=https://$host
APP_PUBLIC_URL=https://$host
# Links in emails (booking, website form, referrals) and the page a mailbox connection returns to.
PUBLIC_APP_URL=https://$host
FRONTEND_URL=https://$host
PUBLIC_API_URL=https://$host/backend
CORS_ORIGINS=https://$host,https://www.$host
LEADX_MAX_WORKSPACES=5
# Oracle blocks outgoing port 25, so mailbox probing stays off.
LEADX_SMTP_PROBE_ENABLED=0

# --- Fill these in (required). Supabase: Project Settings > API. ---
SUPABASE_URL=
SUPABASE_ANON_KEY=
SUPABASE_SERVICE_ROLE_KEY=

# --- Email, lead search and legal details. Remove the # from each line you fill in. ---
EMAIL_PROVIDER=resend
RESEND_FROM=Acelune <no-reply@$host>
EMAIL_FROM=Acelune <no-reply@$host>
#RESEND_API_KEY=
#SERPER_API_KEY=
# Free app token from data.transportation.gov (your profile, developer settings). Without it the trucking data may refuse the server.
#SOCRATA_APP_TOKEN=

# Optional paid proxy. Once set, every search and website visit goes through it. Paste your gateway URL, or a Geonix key.
#LEADX_DIRECTORY_PROXY=
#GEONIX_API_KEY=
#ERROR_REPORT_DSN=
#NEXT_PUBLIC_LEGAL_ENTITY=
#NEXT_PUBLIC_LEGAL_ADDRESS=
#NEXT_PUBLIC_GOVERNING_LAW=
#NEXT_PUBLIC_CONTACT_EMAIL=support@$host
#NEXT_PUBLIC_SECURITY_EMAIL=security@$host

# --- Payments: docs/RAZORPAY_SETUP.md, docs/STRIPE_SETUP.md and docs/CRYPTO_SETUP.md give the names. ---
SETTINGS
echo "Wrote $file (readable by its owner only). Now fill in the blank and # lines."
