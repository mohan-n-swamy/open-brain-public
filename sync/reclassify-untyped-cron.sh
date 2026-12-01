#!/usr/bin/env bash
# reclassify-untyped-cron.sh — VPS cron wrapper for the type backfill script.
#
# Schedule: 02:00 daily (in the dead zone before voc-dashboard's 06:00 sync).
# Per-run cap: 1000 chunks (~4h on llama3.2:3b CPU). Backfill of ~10K untyped
# chunks → ~10 nights to clear. Self-healing: failures stay NULL, get retried
# next night.
#
# Install on VPS:
#   chmod +x /opt/open-brain/sync/reclassify-untyped-cron.sh
#   mkdir -p /var/log/openbrain
#   ( crontab -l 2>/dev/null; echo '0 2 * * * /opt/open-brain/sync/reclassify-untyped-cron.sh' ) | crontab -

set -euo pipefail

REPO=/opt/open-brain
LOG_DIR=/var/log/openbrain
LOG="$LOG_DIR/reclassify-$(date +%Y%m%d-%H%M).log"

mkdir -p "$LOG_DIR"

cd "$REPO"

# Pull DB password from compose env. cut -d= -f2- handles passwords containing '='.
export DB_PASSWORD
DB_PASSWORD=$(grep "^POSTGRES_PASSWORD" compose/.env | cut -d= -f2-)

{
    echo "=== reclassify-untyped run @ $(date -Iseconds) ==="
    "$REPO/sync/.venv/bin/python3" "$REPO/sync/reclassify-untyped.py" --limit 1000
    echo "=== done @ $(date -Iseconds) ==="
} >> "$LOG" 2>&1
