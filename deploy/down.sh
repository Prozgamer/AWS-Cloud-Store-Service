#!/usr/bin/env bash
set -euo pipefail

# Завантажуємо змінні середовища та збережений стан розгортання
for f in secret.env ../secret.env .deploy_state.env ../.deploy_state.env; do
  if [[ -f "$f" ]]; then
    set -a
    source "$f"
    set +a
  fi
done

REGION="${REGION:-us-east-1}"

echo "1. Видаляємо інстанси EC2..."
INSTANCE_IDS=()
for id in "${SHOP_ID:-}" "${WAREHOUSE_ID:-}" "${BANK_ID:-}"; do
  [[ -n "$id" ]] && INSTANCE_IDS+=("$id")
done

if [[ ${#INSTANCE_IDS[@]} -gt 0 ]]; then
  aws ec2 terminate-instances --region "$REGION" --instance-ids "${INSTANCE_IDS[@]}" >/dev/null || true
  aws ec2 wait instance-terminated --region "$REGION" --instance-ids "${INSTANCE_IDS[@]}" || true
fi

echo "2. Видаляємо екземпляр RDS..."
if [[ -n "${DB_INSTANCE_ID:-}" ]]; then
  aws rds delete-db-instance \
    --region "$REGION" \
    --db-instance-identifier "$DB_INSTANCE_ID" \
    --skip-final-snapshot \
    --delete-automated-backups >/dev/null || true
  aws rds wait db-instance-deleted --region "$REGION" --db-instance-identifier "$DB_INSTANCE_ID" || true
fi

echo "3. Очищаємо та видаляємо S3-бакет..."
if [[ -n "${S3_BUCKET:-}" ]]; then
  aws s3 rm "s3://${S3_BUCKET}" --recursive --region "$REGION" >/dev/null || true
  aws s3api delete-bucket --bucket "$S3_BUCKET" --region "$REGION" >/dev/null || true
fi

echo "4. Видаляємо Security Groups..."
# Спочатку видаляємо RDS SG (вона посилається на сервісні SG)
[[ -n "${SG_RDS:-}" ]] && aws ec2 delete-security-group --region "$REGION" --group-id "$SG_RDS" >/dev/null || true
# Потім workers SG (посилається на shop SG)
[[ -n "${SG_WORKERS:-}" ]] && aws ec2 delete-security-group --region "$REGION" --group-id "$SG_WORKERS" >/dev/null || true
# І наостанок shop SG
[[ -n "${SG_SHOP:-}" ]] && aws ec2 delete-security-group --region "$REGION" --group-id "$SG_SHOP" >/dev/null || true

rm -f .deploy_state.env ../.deploy_state.env
echo "Усі ресурси успішно видалено."