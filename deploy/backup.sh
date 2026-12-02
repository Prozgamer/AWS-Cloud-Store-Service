#!/usr/bin/env bash
set -euo pipefail

# Вигружаємо зміни оточення
for f in secret.env ../secret.env .deploy_state.env ../.deploy_state.env /etc/service.env; do
  if [[ -f "$f" ]]; then
    set -a
    source "$f"
    set +a
  fi
done

: "${DB_HOST:?Треба задати DB_HOST}"
: "${DB_USER:?Треба задати DB_USER}"
: "${DB_PASSWORD:?Треба задати DB_PASSWORD}"

DB_PORT="${DB_PORT:-5432}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_DIR="${BACKUP_DIR}/${TIMESTAMP}"

mkdir -p "$OUT_DIR"
export PGPASSWORD="$DB_PASSWORD"

for db in shop warehouse bank; do
  pg_dump \
    -h "$DB_HOST" \
    -p "$DB_PORT" \
    -U "$DB_USER" \
    -d "$db" \
    -F p \
    > "${OUT_DIR}/${db}.sql"
  echo "Був зроблений дамп для БД '${db}': ${OUT_DIR}/${db}.sql"
done

# Завантаження до бакету
if [[ -n "${S3_BUCKET:-}" ]]; then
  aws s3 cp "$OUT_DIR" "s3://${S3_BUCKET}/backups/${TIMESTAMP}/" --recursive --region "${AWS_REGION:-${REGION:-us-east-1}}"
  echo "Дампи вивантажені s3://${S3_BUCKET}/backups/${TIMESTAMP}/"
fi