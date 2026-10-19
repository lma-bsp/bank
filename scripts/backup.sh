#!/usr/bin/env bash
# Daily logical backup of the bank database. Keeps 14 days. Run from cron.
# The dump holds every customer's history and the partner secrets: readable by this user only.
set -euo pipefail
umask 077
DIR="${BANK_BACKUP_DIR:-/var/backups/bank}"
mkdir -p "$DIR"
chmod 700 "$DIR"
OUT="$DIR/bank-$(date -u +%Y%m%dT%H%M%SZ).sql.gz"
docker exec bank-postgres-1 pg_dump -U bank --no-owner bank | gzip -9 > "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
find "$DIR" -name 'bank-*.sql.gz' -mtime +14 -delete
echo "wrote $OUT ($(du -h "$OUT" | cut -f1))"
