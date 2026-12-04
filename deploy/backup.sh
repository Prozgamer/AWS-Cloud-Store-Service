#!/usr/bin/env bash
set -euo pipefail

for f in \
  "./secret.env" \
  "../secret.env" \
  "$HOME/secret.env" \
  "./.deploy_state.env" \
  "../.deploy_state.env" \
  "$HOME/.deploy_state.env" \
  "/etc/shop.env" \
  "/etc/service.env"; do
  if [[ -f "$f" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$f"
    set +a
  fi
done

REGION="${AWS_REGION:-${REGION:-us-east-1}}"
export AWS_DEFAULT_REGION="$REGION"

install_or_pick_pg_dump() {
  local candidate
  for candidate in /usr/pgsql-18/bin/pg_dump /usr/pgsql-17/bin/pg_dump; do
    if [[ -x "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done

  if command -v dnf >/dev/null 2>&1; then
    local pkg=""
    for pkg in postgresql18 postgresql17; do
      if dnf list --available "$pkg" >/dev/null 2>&1; then
        if [[ "$(id -u)" -eq 0 ]]; then
          dnf install -y "$pkg" >/dev/null 2>&1 || true
        elif command -v sudo >/dev/null 2>&1; then
          sudo dnf install -y "$pkg" >/dev/null 2>&1 || true
        fi
        break
      fi
    done
  fi

  for candidate in /usr/pgsql-18/bin/pg_dump /usr/pgsql-17/bin/pg_dump; do
    if [[ -x "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done

  if command -v pg_dump >/dev/null 2>&1; then
    command -v pg_dump
    return 0
  fi

  return 1
}

run_local_dump() {
  : "${DB_HOST:?Треба задати DB_HOST}"
  : "${DB_PASSWORD:?Треба задати DB_PASSWORD}"
  DB_USER="${DB_USER:-appuser}"
  DB_PORT="${DB_PORT:-5432}"
  BACKUP_DIR="${BACKUP_DIR:-/tmp/backups}"
  TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
  OUT_DIR="${BACKUP_DIR}/${TIMESTAMP}"

  PG_DUMP_BIN="$(install_or_pick_pg_dump)" || {
    echo "Помилка: pg_dump не знайдено." >&2
    exit 1
  }

  mkdir -p "$OUT_DIR"
  export PGPASSWORD="$DB_PASSWORD"

  for db in shop warehouse bank; do
    "$PG_DUMP_BIN" \
      -h "$DB_HOST" \
      -p "$DB_PORT" \
      -U "$DB_USER" \
      -d "$db" \
      -F p \
      > "${OUT_DIR}/${db}.sql"
    echo "Зроблено дамп БД '${db}': ${OUT_DIR}/${db}.sql"
  done

  if [[ -n "${S3_BUCKET:-}" ]]; then
    aws s3 cp "$OUT_DIR" "s3://${S3_BUCKET}/backups/${TIMESTAMP}/" \
      --recursive \
      --region "$REGION"
    echo "Дампи вивантажені до s3://${S3_BUCKET}/backups/${TIMESTAMP}/"
  else
    echo "Увага: S3_BUCKET не задано, вивантаження в S3 пропущено."
  fi
}

if curl -s -m 2 -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 60" >/dev/null 2>&1; then
  run_local_dump
  exit 0
fi

: "${SHOP_ID:?Треба задати SHOP_ID}"
: "${DB_HOST:?Треба задати DB_HOST}"
: "${DB_PASSWORD:?Треба задати DB_PASSWORD}"
: "${S3_BUCKET:?Треба задати S3_BUCKET}"
DB_USER="${DB_USER:-appuser}"
DB_PORT="${DB_PORT:-5432}"

PARAMS_FILE="$(mktemp)"
trap 'rm -f "$PARAMS_FILE"' EXIT

cat <<EOF > "$PARAMS_FILE"
{
  "commands": [
    "set -euo pipefail",
    "PG_DUMP_BIN=\$(command -v pg_dump || true)",
    "for pkg in postgresql18 postgresql17; do if dnf list --available \"\$pkg\" >/dev/null 2>&1; then sudo dnf install -y \"\$pkg\" >/dev/null 2>&1 || true; break; fi; done",
    "for c in /usr/pgsql-18/bin/pg_dump /usr/pgsql-17/bin/pg_dump \$(command -v pg_dump || true); do if [ -n \"\$c\" ] && [ -x \"\$c\" ]; then PG_DUMP_BIN=\"\$c\"; break; fi; done",
    "test -n \"\$PG_DUMP_BIN\"",
    "TS=\$(date -u +%Y%m%dT%H%M%SZ)",
    "OUT=\"/tmp/backups/\$TS\"",
    "mkdir -p \"\$OUT\"",
    "export PGPASSWORD='${DB_PASSWORD}'",
    "for db in shop warehouse bank; do \"\$PG_DUMP_BIN\" -h '${DB_HOST}' -p '${DB_PORT}' -U '${DB_USER}' -d \"\$db\" -F p > \"\$OUT/\${db}.sql\"; echo \"DUMP_OK:\$db\"; done",
    "aws s3 cp \"\$OUT\" \"s3://${S3_BUCKET}/backups/\$TS/\" --recursive --region '${REGION}'",
    "echo \"UPLOAD_DONE:s3://${S3_BUCKET}/backups/\$TS/\""
  ]
}
EOF

if command -v cygpath >/dev/null 2>&1; then
  PARAMS_ARG="file://$(cygpath -m "$PARAMS_FILE")"
else
  PARAMS_ARG="file://$PARAMS_FILE"
fi

CMD_ID=$(aws ssm send-command \
  --region "$REGION" \
  --instance-ids "$SHOP_ID" \
  --document-name "AWS-RunShellScript" \
  --parameters "$PARAMS_ARG" \
  --query "Command.CommandId" \
  --output text)

for _ in $(seq 1 45); do
  STATUS=$(aws ssm get-command-invocation \
    --region "$REGION" \
    --command-id "$CMD_ID" \
    --instance-id "$SHOP_ID" \
    --query "Status" \
    --output text 2>/dev/null || echo "Pending")
  case "$STATUS" in
    Success)
      aws ssm get-command-invocation \
        --region "$REGION" \
        --command-id "$CMD_ID" \
        --instance-id "$SHOP_ID" \
        --query "StandardOutputContent" \
        --output text
      exit 0
      ;;
    Failed|Cancelled|TimedOut|AccessDenied)
      aws ssm get-command-invocation \
        --region "$REGION" \
        --command-id "$CMD_ID" \
        --instance-id "$SHOP_ID" \
        --query "[Status, StandardOutputContent, StandardErrorContent]" \
        --output text
      exit 1
      ;;
  esac
  sleep 2
done

echo "Час очікування SSM вичерпано, CommandId: $CMD_ID" >&2
exit 1