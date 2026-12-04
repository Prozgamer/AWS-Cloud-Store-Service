#!/usr/bin/env bash
set -euo pipefail

if [[ -f ".deploy_state.env" ]]; then
  set -a
  source ".deploy_state.env"
  set +a
fi

if [[ -f "secret.env" ]]; then
  set -a
  source "secret.env"
  set +a
elif [[ -f "../secret.env" ]]; then
  set -a
  source "../secret.env"
  set +a
fi

REGION="${REGION:-us-east-1}"
DB_USER="${DB_USER:-appuser}"
: "${DB_PASSWORD:?Потрібно задати DB_PASSWORD у secret.env або середовищі}"
: "${DB_HOST:?Потрібно задати DB_HOST у .deploy_state.env або середовищі}"
: "${S3_BUCKET:?Потрібно задати S3_BUCKET у .deploy_state.env або середовищі}"
: "${SHOP_ID:?Потрібно задати SHOP_ID у .deploy_state.env або середовищі}"

TS="${1:-}"
if [[ -z "$TS" ]]; then
  echo "Використання: bash ./deploy/restore.sh <TIMESTAMP>"
  echo "Приклад:     bash ./deploy/restore.sh 20261204T231452Z"
  exit 1
fi

LOCAL_DIR="./restore/$TS"
STAGE_PREFIX="restore-stage/$TS"
REMOTE_DIR="/tmp/restore-$TS"

cleanup_local() {
  rm -rf "./restore" || true
}
trap cleanup_local EXIT

mkdir -p "$LOCAL_DIR"
aws s3 cp "s3://${S3_BUCKET}/backups/${TS}/" "$LOCAL_DIR/" --recursive --region "$REGION"
aws s3 cp "$LOCAL_DIR/" "s3://${S3_BUCKET}/${STAGE_PREFIX}/" --recursive --region "$REGION" >/dev/null

# Генеруємо одноразовий віддалений скрипт для виконання на EC2 через SSM
REMOTE_SCRIPT_FILE=$(mktemp)
cat <<EOF > "$REMOTE_SCRIPT_FILE"
#!/usr/bin/env bash
set -euo pipefail

sudo systemctl stop shop.service || true

mkdir -p "$REMOTE_DIR"
aws s3 cp "s3://${S3_BUCKET}/${STAGE_PREFIX}/" "$REMOTE_DIR/" --recursive --region "$REGION" >/dev/null

PSQL_BIN=\$(command -v psql || find /usr/pgsql-18/bin /usr/pgsql-17/bin -name psql 2>/dev/null | head -n 1 || true)
if [[ -z "\$PSQL_BIN" ]]; then
  echo "ERROR: psql not found on instance" >&2
  exit 1
fi

export PGPASSWORD="${DB_PASSWORD}"

for db in bank shop warehouse; do
  "\$PSQL_BIN" -h "${DB_HOST}" -p 5432 -U "${DB_USER}" -d postgres -v ON_ERROR_STOP=1 \
    -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '\$db' AND pid <> pg_backend_pid();" \
    -c "DROP DATABASE IF EXISTS \\"\$db\\";" \
    -c "CREATE DATABASE \\"\$db\\";"

  "\$PSQL_BIN" -h "${DB_HOST}" -p 5432 -U "${DB_USER}" -d "\$db" -v ON_ERROR_STOP=1 \
    -f "${REMOTE_DIR}/\${db}.sql"

  echo "RESTORED_OK:\$db"
done

sudo systemctl start shop.service
sleep 3
systemctl is-active shop.service

rm -rf "$REMOTE_DIR"
aws s3 rm "s3://${S3_BUCKET}/${STAGE_PREFIX}/" --recursive --region "$REGION" >/dev/null 2>&1 || true
EOF

REMOTE_B64=$(base64 -w0 "$REMOTE_SCRIPT_FILE" 2>/dev/null || base64 "$REMOTE_SCRIPT_FILE" | tr -d '\r\n')
rm -f "$REMOTE_SCRIPT_FILE"

PARAMS_FILE=$(mktemp)
cat <<EOF > "$PARAMS_FILE"
{
  "commands": [
    "echo '${REMOTE_B64}' | base64 -d > /tmp/do_restore_${TS}.sh",
    "chmod +x /tmp/do_restore_${TS}.sh",
    "bash /tmp/do_restore_${TS}.sh",
    "rm -f /tmp/do_restore_${TS}.sh"
  ]
}
EOF

WIN_PARAMS_PATH=$(cygpath -w "$PARAMS_FILE" 2>/dev/null || printf '%s' "$PARAMS_FILE")
CMD_ID=$(aws ssm send-command \
  --region "$REGION" \
  --instance-ids "$SHOP_ID" \
  --document-name "AWS-RunShellScript" \
  --parameters "file://${WIN_PARAMS_PATH}" \
  --query "Command.CommandId" --output text)

rm -f "$PARAMS_FILE"

for _ in $(seq 1 60); do
  STATUS=$(aws ssm get-command-invocation \
    --region "$REGION" \
    --command-id "$CMD_ID" \
    --instance-id "$SHOP_ID" \
    --query "Status" --output text 2>/dev/null || echo "Pending")
  case "$STATUS" in
    Success)
      aws ssm get-command-invocation \
        --region "$REGION" \
        --command-id "$CMD_ID" \
        --instance-id "$SHOP_ID" \
        --query "StandardOutputContent" --output text
      exit 0
      ;;
    Failed|Cancelled|TimedOut|AccessDenied)
      aws ssm get-command-invocation \
        --region "$REGION" \
        --command-id "$CMD_ID" \
        --instance-id "$SHOP_ID" \
        --query "[Status, StandardOutputContent, StandardErrorContent]" --output text
      exit 1
      ;;
  esac
  sleep 2
done

echo "ERROR: Timed out waiting for SSM restore command ($CMD_ID)" >&2
exit 1