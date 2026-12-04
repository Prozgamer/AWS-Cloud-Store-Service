#!/usr/bin/env bash
set -euo pipefail

# Завантажуємо локальні змінні та секрети з secret.env
if [[ -f "secret.env" ]]; then
  set -a
  source "secret.env"
  set +a
elif [[ -f "../secret.env" ]]; then
  set -a
  source "../secret.env"
  set +a
fi

REGION="us-east-1"
PROJECT_TAG="lab6-store"
DB_ADMIN_NAME="${DB_PREFIX:-lab6db}"
DB_USER="${DB_USER:-appuser}"
: "${DB_PASSWORD:?Потрібно задати DB_PASSWORD у secret.env або середовищі}"
: "${REPO_URL:?Потрібно задати REPO_URL (посилання на git-репозиторій)}"
REPO_BRANCH="${REPO_BRANCH:-main}"

TMP_FILES=()
cleanup() {
  for f in "${TMP_FILES[@]:-}"; do
    [[ -n "$f" && -f "$f" ]] && rm -f "$f" || true
  done
}
trap cleanup EXIT

# Унікальне ім'я бакета S3 у межах us-east-1
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
S3_BUCKET="${S3_BUCKET:-${PROJECT_TAG}-receipts-${ACCOUNT_ID}}"

# Визначаємо поточний зовнішній IP для обмеження SSH (порт 22)
MY_IP=$(curl -s https://checkip.amazonaws.com)
: "${MY_IP:?Не вдалося визначити поточний зовнішній IP}"

# Отримуємо default VPC та список підмереж
VPC_ID=$(aws ec2 describe-vpcs \
  --region "$REGION" \
  --filters "Name=is-default,Values=true" \
  --query "Vpcs[0].VpcId" --output text)

SUBNET_IDS=($(aws ec2 describe-subnets \
  --region "$REGION" \
  --filters "Name=vpc-id,Values=$VPC_ID" \
  --query "Subnets[*].SubnetId" --output text))

# 1. Створюємо Security Groups згідно з архітектурою
SG_SHOP=$(aws ec2 create-security-group \
  --region "$REGION" \
  --group-name "${PROJECT_TAG}-shop-sg" \
  --description "Shop public port 8080 and SSH" \
  --vpc-id "$VPC_ID" \
  --query "GroupId" --output text)

SG_WORKERS=$(aws ec2 create-security-group \
  --region "$REGION" \
  --group-name "${PROJECT_TAG}-workers-sg" \
  --description "Warehouse 8081 and Bank 8082 from Shop SG only" \
  --vpc-id "$VPC_ID" \
  --query "GroupId" --output text)

SG_RDS=$(aws ec2 create-security-group \
  --region "$REGION" \
  --group-name "${PROJECT_TAG}-rds-sg" \
  --description "RDS access only from services SGs" \
  --vpc-id "$VPC_ID" \
  --query "GroupId" --output text)

# SSH (22) лише з поточної IP-адреси
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_SHOP" \
  --protocol tcp --port 22 --cidr "${MY_IP}/32" >/dev/null
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_WORKERS" \
  --protocol tcp --port 22 --cidr "${MY_IP}/32" >/dev/null

# Магазин (8080) доступний з інтернету
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_SHOP" \
  --protocol tcp --port 8080 --cidr "0.0.0.0/0" >/dev/null

# Склад (8081) та Банк (8082) — лише з Security Group Магазину
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_WORKERS" \
  --protocol tcp --port 8081 --source-group "$SG_SHOP" >/dev/null
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_WORKERS" \
  --protocol tcp --port 8082 --source-group "$SG_SHOP" >/dev/null

# RDS (PostgreSQL 5432) — лише з Security Groups сервісів
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_RDS" \
  --protocol tcp --port 5432 --source-group "$SG_SHOP" >/dev/null
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_RDS" \
  --protocol tcp --port 5432 --source-group "$SG_WORKERS" >/dev/null

# 2. Створюємо бакет S3 для чеків (receipts/<order_id>.json)
aws s3api create-bucket \
  --region "$REGION" \
  --bucket "$S3_BUCKET" >/dev/null

# 3. Створюємо екземпляр RDS PostgreSQL (Single-AZ, без Multi-AZ)
DB_INSTANCE_ID="${PROJECT_TAG}-db"
aws rds create-db-instance \
  --region "$REGION" \
  --db-instance-identifier "$DB_INSTANCE_ID" \
  --db-instance-class db.t3.micro \
  --engine postgres \
  --master-username "$DB_USER" \
  --master-user-password "$DB_PASSWORD" \
  --db-name "$DB_ADMIN_NAME" \
  --allocated-storage 20 \
  --no-multi-az \
  --vpc-security-group-ids "$SG_RDS" \
  --no-publicly-accessible >/dev/null

echo "Очікуємо готовності RDS ($DB_INSTANCE_ID)..."
aws rds wait db-instance-available \
  --region "$REGION" \
  --db-instance-identifier "$DB_INSTANCE_ID"

DB_HOST=$(aws rds describe-db-instances \
  --region "$REGION" \
  --db-instance-identifier "$DB_INSTANCE_ID" \
  --query "DBInstances[0].Endpoint.Address" --output text)

# Отримуємо актуальний AMI Amazon Linux 2023 для us-east-1
AMI_ID=$(aws ec2 describe-images \
  --region "$REGION" \
  --owners amazon \
  --filters "Name=name,Values=al2023-ami-2023*-x86_64" "Name=state,Values=available" \
  --query "sort_by(Images, &CreationDate)[-1].ImageId" --output text)

# Створюємо окремі бази даних для кожного сервісу (shop, warehouse, bank)
ensure_service_databases() {
  local helper_ud_file helper_ud_win_path
  helper_ud_file=$(mktemp)
  TMP_FILES+=("$helper_ud_file")
  helper_ud_win_path=$(cygpath -w "$helper_ud_file" 2>/dev/null || printf '%s' "$helper_ud_file")

  cat <<'EOF' > "$helper_ud_file"
#!/bin/bash
set -euxo pipefail

if ! rpm -q pgdg-redhat-repo >/dev/null 2>&1; then
  dnf install -y https://download.postgresql.org/pub/repos/yum/reporpms/EL-9-x86_64/pgdg-redhat-repo-latest.noarch.rpm >/dev/null 2>&1 || true
fi
dnf -qy module disable postgresql >/dev/null 2>&1 || true
if ! dnf install -y postgresql18 python3-psycopg2 >/dev/null 2>&1; then
  dnf install -y python3-psycopg2
  if command -v docker >/dev/null 2>&1 || dnf install -y docker >/dev/null 2>&1; then
    systemctl enable --now docker >/dev/null 2>&1 || true
    docker pull postgres:18-alpine >/dev/null 2>&1 || true
  fi
fi
EOF
local ud_b64
ud_b64=$(base64 -w0 "$helper_ud_file" 2>/dev/null || base64 "$helper_ud_file" | tr -d '\r\n')

  local helper_id
  helper_id=$(aws ec2 run-instances \
    --region "$REGION" \
    --image-id "$AMI_ID" \
    --instance-type t3.micro \
    --iam-instance-profile Name=LabInstanceProfile \
    --security-group-ids "$SG_RDS" \
    --subnet-id "${SUBNET_IDS[0]}" \
    --user-data "$ud_b64" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=${PROJECT_TAG}-db-init},{Key=Project,Value=${PROJECT_TAG}}]" \
    --query "Instances[0].InstanceId" --output text)

  aws ec2 wait instance-running --region "$REGION" --instance-ids "$helper_id"

  local ssm_ready=0
  for _ in $(seq 1 24); do
    if aws ssm describe-instance-information \
      --region "$REGION" \
      --filters "Key=InstanceIds,Values=$helper_id" \
      --query "InstanceInformationList[0].PingStatus" --output text 2>/dev/null | grep -q "Online"; then
      ssm_ready=1
      break
    fi
    sleep 5
  done

  if [[ "$ssm_ready" -eq 1 ]]; then
    local cmd_id
    cmd_id=$(aws ssm send-command \
      --region "$REGION" \
      --instance-ids "$helper_id" \
      --document-name "AWS-RunShellScript" \
      --parameters "commands=[
        \"dnf install -y python3 python3-pip >/dev/null 2>&1 || true\",
        \"TARGET_DB_HOST='${DB_HOST}' TARGET_ADMIN_DB='${DB_ADMIN_NAME}' TARGET_DB_USER='${DB_USER}' TARGET_DB_PASSWORD='${DB_PASSWORD}' python3 -c \\\"import os, psycopg2; from psycopg2 import sql; from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT; conn=psycopg2.connect(host=os.environ['TARGET_DB_HOST'], port=5432, dbname=os.environ['TARGET_ADMIN_DB'], user=os.environ['TARGET_DB_USER'], password=os.environ['TARGET_DB_PASSWORD']); conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT); cur=conn.cursor(); [ (cur.execute('SELECT 1 FROM pg_database WHERE datname=%s', (d,)), cur.fetchone() or cur.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(d)))) for d in ('shop','warehouse','bank') ]; cur.close(); conn.close(); print('DATABASES_READY')\\\"\"
      ]" \
      --query "Command.CommandId" --output text || true)

    if [[ -n "${cmd_id:-}" ]]; then
      aws ssm wait command-executed \
        --region "$REGION" \
        --command-id "$cmd_id" \
        --instance-id "$helper_id" || true
      aws ssm get-command-invocation \
        --region "$REGION" \
        --command-id "$cmd_id" \
        --instance-id "$helper_id" \
        --query "[Status, StandardOutputContent, StandardErrorContent]" \
        --output text || true
    fi
  else
    echo "Увага: helper EC2 не перейшов у статус Online у SSM."
  fi

  aws ec2 terminate-instances --region "$REGION" --instance-ids "$helper_id" >/dev/null
  aws ec2 wait instance-terminated --region "$REGION" --instance-ids "$helper_id"
}

echo "Створюємо окремі БД (shop, warehouse, bank) у RDS..."
ensure_service_databases

# Функція запуску одного сервісу на EC2 (t3.micro) з user data та LabInstanceProfile
launch_service_ec2() {
  local svc_name="$1"
  local svc_port="$2"
  local sg_id="$3"
  local extra_env="$4"

  local ud_file ud_win_path
  ud_file=$(mktemp)
  TMP_FILES+=("$ud_file")
  ud_win_path=$(cygpath -w "$ud_file" 2>/dev/null || printf '%s' "$ud_file")

  cat <<EOF > "$ud_file"
#!/bin/bash
set -euxo pipefail

# Оновлюємо пакети та ставимо Python 3, pip і git на Amazon Linux 2023
dnf update -y
dnf install -y python3 python3-pip git

git clone --branch "$REPO_BRANCH" "$REPO_URL" /opt/app
cd /opt/app

python3 -m venv /opt/app/venv
/opt/app/venv/bin/pip install --upgrade pip
/opt/app/venv/bin/pip install -r /opt/app/services/${svc_name}/requirements.txt

# Записуємо змінні середовища у файл для systemd
cat <<ENVFILE > /etc/service.env
PORT=${svc_port}
DB_HOST=${DB_HOST}
DB_PORT=5432
DB_USER=${DB_USER}
DB_PASSWORD=${DB_PASSWORD}
S3_BUCKET=${S3_BUCKET}
AWS_REGION=${REGION}
${extra_env}
ENVFILE

# Копіюємо та запускаємо службу systemd з Restart=always
cp /opt/app/deploy/systemd/${svc_name}.service /etc/systemd/system/${svc_name}.service
systemctl daemon-reload
systemctl enable --now ${svc_name}.service
EOF
  local ud_b64
  ud_b64=$(base64 -w0 "$ud_file" 2>/dev/null || base64 "$ud_file" | tr -d '\r\n')
  aws ec2 run-instances \
    --region "$REGION" \
    --image-id "$AMI_ID" \
    --instance-type t3.micro \
    --iam-instance-profile Name=LabInstanceProfile \
    --security-group-ids "$sg_id" \
    --subnet-id "${SUBNET_IDS[0]}" \
    --user-data "$ud_b64" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=${PROJECT_TAG}-${svc_name}},{Key=Project,Value=${PROJECT_TAG}}]" \
    --query "Instances[0].InstanceId" --output text
}

# Спочатку піднімаємо Склад (8081) і Банк (8082), щоб отримати їхні приватні IP
WAREHOUSE_ID=$(launch_service_ec2 "warehouse" "8081" "$SG_WORKERS" "DB_NAME=warehouse")
BANK_ID=$(launch_service_ec2 "bank" "8082" "$SG_WORKERS" "DB_NAME=bank")

aws ec2 wait instance-running --region "$REGION" --instance-ids "$WAREHOUSE_ID" "$BANK_ID"

WAREHOUSE_IP=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$WAREHOUSE_ID" \
  --query "Reservations[0].Instances[0].PrivateIpAddress" --output text)
BANK_IP=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$BANK_ID" \
  --query "Reservations[0].Instances[0].PrivateIpAddress" --output text)

# Піднімаємо Магазин (8080) з адресами Складу та Банку
SHOP_ID=$(launch_service_ec2 "shop" "8080" "$SG_SHOP" "DB_NAME=shop
WAREHOUSE_URL=http://${WAREHOUSE_IP}:8081
BANK_URL=http://${BANK_IP}:8082")

aws ec2 wait instance-running --region "$REGION" --instance-ids "$SHOP_ID"

SHOP_PUBLIC_IP=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$SHOP_ID" \
  --query "Reservations[0].Instances[0].PublicIpAddress" --output text)

# Зберігаємо стан створених ресурсів у файл
cat <<STATE > .deploy_state.env
REGION=${REGION}
PROJECT_TAG=${PROJECT_TAG}
VPC_ID=${VPC_ID}
SG_SHOP=${SG_SHOP}
SG_WORKERS=${SG_WORKERS}
SG_RDS=${SG_RDS}
S3_BUCKET=${S3_BUCKET}
DB_INSTANCE_ID=${DB_INSTANCE_ID}
DB_HOST=${DB_HOST}
SHOP_ID=${SHOP_ID}
WAREHOUSE_ID=${WAREHOUSE_ID}
BANK_ID=${BANK_ID}
SHOP_PUBLIC_IP=${SHOP_PUBLIC_IP}
WAREHOUSE_IP=${WAREHOUSE_IP}
BANK_IP=${BANK_IP}
STATE

echo "Готово!"
echo "Shop URL: http://${SHOP_PUBLIC_IP}:8080"