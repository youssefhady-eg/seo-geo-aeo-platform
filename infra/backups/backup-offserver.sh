#!/usr/bin/env bash
set -euo pipefail

# Daily encrypted off-server backup for PostgreSQL Site Brain + n8n workflows
# Run via host cron: 0 3 * * * /opt/seo-geo-aeo-platform/infra/backups/backup-offserver.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$(dirname "$SCRIPT_DIR")"
set -a
source "$INFRA_DIR/.env"
set +a

TIMESTAMP="$(date -u +%Y%m%d_%H%M%S)"
TMP_DIR="/tmp/seo_backup_${TIMESTAMP}"
mkdir -p "$TMP_DIR"

cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

# 1. Dump PostgreSQL Site Brain & n8n DB
docker exec seo_postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f "/tmp/site_brain_${TIMESTAMP}.dump"
docker cp "seo_postgres:/tmp/site_brain_${TIMESTAMP}.dump" "$TMP_DIR/site_brain_${TIMESTAMP}.dump"
docker exec seo_postgres rm -f "/tmp/site_brain_${TIMESTAMP}.dump"

# 2. Export n8n workflows (sanitized JSON)
docker exec seo_n8n n8n export:workflow --all --output="/tmp/workflows_${TIMESTAMP}.json" || true
docker cp "seo_n8n:/tmp/workflows_${TIMESTAMP}.json" "$TMP_DIR/workflows_${TIMESTAMP}.json" || true
docker exec seo_n8n rm -f "/tmp/workflows_${TIMESTAMP}.json" || true

# 3. Archive and encrypt with symmetric GPG passphrase
ARCHIVE_NAME="seo_platform_backup_${TIMESTAMP}.tar.gz.gpg"
tar -czf - -C "$TMP_DIR" . | gpg --batch --yes --passphrase "$BACKUP_ENCRYPTION_PASSPHRASE" -c -o "/tmp/${ARCHIVE_NAME}"

# 4. Upload to S3 / Cloudflare R2 / Backblaze B2
aws s3 cp "/tmp/${ARCHIVE_NAME}" "${S3_BACKUP_BUCKET}/${ARCHIVE_NAME}"
rm -f "/tmp/${ARCHIVE_NAME}"

echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Off-server backup uploaded: ${ARCHIVE_NAME}"