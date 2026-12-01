#!/usr/bin/env bash
# backup-pg.sh — nightly pg_dump of the openbrain database.
#
# Runs on the knowledge_garden VPS itself (not the Mac). Writes a gzipped dump
# into ~/.knowledge_garden-backup/openbrain/. Keeps 14 days of rolling backups.
#
# Phase-6 data safety. The DB is derived from Obsidian so it's technically
# recoverable by re-running the vault importer — but that costs hours of
# CPU-Ollama time. A dump makes recovery minutes.
#
# Usage (on the VPS):
#   ./sync/backup-pg.sh
# Or as a root cron / systemd-timer / launchd plist on the VPS:
#   5 2 * * *  /opt/open-brain/sync/backup-pg.sh >> /var/log/openbrain-backup.log 2>&1
#
# Exit codes:
#   0 = dump succeeded, file written, verified non-empty
#   1 = dump failed or produced empty file
#   2 = preconditions missing (container not running, etc.)

set -euo pipefail

CONTAINER="openbrain-db"
DB_USER="${DB_USER:-postgres}"
DB_NAME="${DB_NAME:-openbrain}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/.knowledge_garden-backup/openbrain}"
RETAIN_DAYS="${RETAIN_DAYS:-14}"

ts() { date '+%Y-%m-%dT%H:%M:%S%z'; }

log() { printf '%s  %s\n' "$(ts)" "$*"; }

# --- Preconditions ------------------------------------------------------

if ! docker ps --format '{{.Names}}' | grep -qx "$CONTAINER"; then
  log "ERROR: container $CONTAINER is not running"
  exit 2
fi

if ! docker exec "$CONTAINER" pg_isready -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
  log "ERROR: $CONTAINER is running but pg_isready failed"
  exit 2
fi

mkdir -p "$BACKUP_DIR"

# --- Dump --------------------------------------------------------------

date_suffix="$(date '+%Y-%m-%d')"
dump_file="$BACKUP_DIR/openbrain-$date_suffix.sql.gz"

log "dumping $DB_NAME from $CONTAINER -> $dump_file"

# Stream the dump through gzip. Set pipefail so a failure in pg_dump
# propagates; without pipefail, gzip's 0 exit would mask it.
if ! docker exec "$CONTAINER" pg_dump -U "$DB_USER" -d "$DB_NAME" --no-owner --no-privileges \
       | gzip -9 > "$dump_file"; then
  log "ERROR: pg_dump pipeline failed"
  rm -f "$dump_file"
  exit 1
fi

# --- Sanity check -------------------------------------------------------

size=$(stat -c '%s' "$dump_file" 2>/dev/null || stat -f '%z' "$dump_file")
if [ "${size:-0}" -lt 1024 ]; then
  log "ERROR: dump file suspiciously small (${size} bytes). Removing."
  rm -f "$dump_file"
  exit 1
fi

# Verify gzip integrity
if ! gzip -t "$dump_file"; then
  log "ERROR: dump file failed gzip integrity check. Removing."
  rm -f "$dump_file"
  exit 1
fi

log "OK  size=$size  file=$dump_file"

# --- Rotation -----------------------------------------------------------

# Delete dumps older than RETAIN_DAYS. -mtime +N matches files strictly
# older than N days, so +14 keeps today + 14 prior days = 15 files.
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'openbrain-*.sql.gz' \
  -mtime "+$RETAIN_DAYS" -print -delete | while read -r old; do
    log "rotated  $old"
  done

# --- Summary (stdout so cron can pipe it into a digest) -----------------

echo
echo "=== backup summary ==="
ls -lh "$BACKUP_DIR" | head -20
echo
echo "free space:"
df -h "$BACKUP_DIR" | tail -1
