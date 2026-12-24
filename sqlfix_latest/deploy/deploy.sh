#!/usr/bin/env bash
# Puts one version live, and goes back to the previous one by itself when the new one is not healthy.
#   LEADX_ENV_FILE=/etc/leadx/production.env deploy/deploy.sh <commit>
# Database files are never applied here. They only add things, so apply them BEFORE this; the previous version keeps working with them.
set -euo pipefail
version="${1:?commit to deploy}"
cd "$(dirname "$0")/.."
: "${LEADX_ENV_FILE:?file with the production settings, outside the repository}"
[ -z "$(git status --porcelain)" ] || { echo "The folder has changes that are not committed. Nothing was done."; exit 1; }
previous="$(git rev-parse HEAD)"
compose() { docker compose --env-file "$LEADX_ENV_FILE" -f docker-compose.production.yml "$@"; }
up() {
  git checkout -q --detach "$1" && LEADX_RELEASE="$(git rev-parse --short HEAD)" && export LEADX_RELEASE &&
    compose build && compose up -d --remove-orphans --scale "worker=${WORKERS:-2}" --wait --wait-timeout "${WAIT_SECONDS:-300}"
}
git fetch -q origin 2>/dev/null || echo "could not reach the repository server, using what is here"
target="$(git rev-parse --verify -q "$version^{commit}")" || { echo "Unknown version: $version. Nothing was done."; exit 1; }
if up "$target"; then echo "LIVE $target (before: $previous)"; exit 0; fi
echo "$target is not healthy, going back to $previous"
compose logs --tail 40 api worker portal || true
if up "$previous"; then echo "ROLLED BACK to $previous"; else echo "ROLLBACK FAILED. Look at: docker compose ps"; fi
exit 1
