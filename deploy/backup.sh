#!/usr/bin/env bash
# Nightly backup of the database and the scanned bills. Run as root (cron does this).
set -euo pipefail
STAMP=$(date +%Y%m%d-%H%M)
DEST=/var/backups/garment
mkdir -p "$DEST"
set -a; . /etc/garment/env; set +a
MEDIA="${MEDIA_ROOT:-/var/lib/garment/media}"

PGPASSWORD="$DB_PASSWORD" pg_dump -h "${DB_HOST:-127.0.0.1}" -U "$DB_USER" "$DB_NAME" | gzip > "$DEST/db-$STAMP.sql.gz"
tar -czf "$DEST/media-$STAMP.tar.gz" -C "$(dirname "$MEDIA")" "$(basename "$MEDIA")"
find "$DEST" -type f -mtime +30 -delete          # keep 30 days here
echo "backup $STAMP done"
# A backup on the same server is not enough. Copy $DEST somewhere else too (another computer or a cloud bucket).
