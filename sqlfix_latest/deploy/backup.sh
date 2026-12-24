#!/usr/bin/env bash
# Second backup, next to the one Supabase makes. Run nightly from cron, on a different computer than the database:
#   15 2 * * * BACKUP_DATABASE_URL_FILE=/etc/leadx/backup-url BACKUP_DIR=/var/backups/leadx /opt/leadx/sqlfix_latest/deploy/backup.sh
# The file holds the direct (not pooled) Postgres address and must be readable by its owner only. pg_dump must be as new as the server.
set -euo pipefail
umask 077
: "${BACKUP_DATABASE_URL_FILE:?file with the Postgres address}" "${BACKUP_DIR:?folder for the backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
mkdir -p "$BACKUP_DIR"
exec 9>"$BACKUP_DIR/.lock"; flock -n 9 || { echo "another backup is running"; exit 1; }
part="$BACKUP_DIR/unfinished.part"  # the next run overwrites it
done_file="$BACKUP_DIR/leadx-$(date -u +%Y%m%dT%H%M%SZ).dump"
pg_dump --format=custom --no-owner --schema=public --schema=auth --file="$part" "$(cat "$BACKUP_DATABASE_URL_FILE")"
listing="$(pg_restore --list "$part")"
[[ "$listing" == *"TABLE DATA public tenants "* ]] || { echo "backup is incomplete"; exit 1; }
mv "$part" "$done_file"
# Old backups go only after a new one is complete.
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'leadx-*.dump' -mtime "+$KEEP_DAYS" -delete
# Optional address (for example healthchecks.io) that warns when a night is missed.
if [ -n "${BACKUP_PING_URL:-}" ]; then curl -fsS -m 10 "$BACKUP_PING_URL" >/dev/null || echo "backup made, but the ping failed"; fi
echo "$done_file $(du -h "$done_file" | cut -f1)"
