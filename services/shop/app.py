from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
import uuid
import boto3
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
import psycopg2
from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT
import requests

DB_HOST = os.environ["DB_HOST"]
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_USER = os.environ["DB_USER"]
DB_PASSWORD = os.environ["DB_PASSWORD"]
DB_NAME = os.getenv("DB_NAME", "shop")

WAREHOUSE_URL = os.environ["WAREHOUSE_URL"].rstrip("/")
BANK_URL = os.environ["BANK_URL"].rstrip("/")
S3_BUCKET = os.environ["S3_BUCKET"]
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")

s3_client = boto3.client("s3", region_name=AWS_REGION)


def _connect(dbname: str):
  return psycopg2.connect(
      host=DB_HOST,
      port=DB_PORT,
      user=DB_USER,
      password=DB_PASSWORD,
      dbname=dbname,
  )


def init_db():
  # Створюємо базу shop за потреби
  sys_conn = _connect("postgres")
  sys_conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
  with sys_conn.cursor() as cur:
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,))
    if not cur.fetchone():
      cur.execute(f'CREATE DATABASE "{DB_NAME}"')
  sys_conn.close()

  # Створюємо таблицю замовлень
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute("""
                    CREATE TABLE IF NOT EXISTS orders (
                        order_id VARCHAR(64) PRIMARY KEY,
                        user_id VARCHAR(32) NOT NULL,
                        product_id VARCHAR(32) NOT NULL,
                        qty INT NOT NULL,
                        amount INT NOT NULL,
                        status VARCHAR(16) NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                """)
  finally:
    conn.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
  init_db()
  yield


app = FastAPI(title="Shop Service", lifespan=lifespan)


class CreateOrderRequest(BaseModel):
  user: str
  product: str
  qty: int = Field(default=1, gt=0)


def _save_order(
    order_id: str, user: str, product: str, qty: int, amount: int, status: str
):
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO orders (order_id, user_id, product_id, qty, amount, status)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (order_id) DO UPDATE SET status = EXCLUDED.status;
            """,
            (order_id, user, product, qty, amount, status),
        )
  finally:
    conn.close()


def _upload_receipt(receipt: dict):
  # Зберігаємо чек підтвердженого замовлення в S3 за ключем receipts/<order_id>.json
  key = f"receipts/{receipt['order_id']}.json"
  s3_client.put_object(
      Bucket=S3_BUCKET,
      Key=key,
      Body=json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8"),
      ContentType="application/json",
  )


@app.post("/orders", status_code=201)
def create_order(req: CreateOrderRequest):
  order_id = str(uuid.uuid4())

  # 1. Отримуємо актуальну ціну товару та резервуємо товар на Складі
  try:
    stock_resp = requests.get(f"{WAREHOUSE_URL}/stock", timeout=5)
    stock_resp.raise_for_status()
    prices = stock_resp.json().get("prices", {})
    if req.product not in prices:
      raise HTTPException(status_code=404, detail="product_not_found")
    total_amount = int(prices[req.product]) * req.qty

    res_resp = requests.post(
        f"{WAREHOUSE_URL}/reserve",
        json={"product": req.product, "qty": req.qty},
        timeout=5,
    )
  except HTTPException:
    raise
  except requests.RequestException:
    return JSONResponse(status_code=503, content={"error": "service_unavailable"})

  if res_resp.status_code == 409:
    _save_order(order_id, req.user, req.product, req.qty, total_amount, "FAILED")
    return JSONResponse(status_code=409, content={"error": "out_of_stock"})
  if res_resp.status_code >= 500:
    return JSONResponse(status_code=503, content={"error": "service_unavailable"})

  # 2. Списуємо кошти в Банку
  try:
    chg_resp = requests.post(
        f"{BANK_URL}/charge",
        json={"user": req.user, "amount": total_amount},
        timeout=5,
    )
  except requests.RequestException:
    # Якщо Банк недоступний — повертаємо товар на Склад
    try:
      requests.post(
          f"{WAREHOUSE_URL}/release",
          json={"product": req.product, "qty": req.qty},
          timeout=5,
      )
    except requests.RequestException:
      pass
    return JSONResponse(status_code=503, content={"error": "service_unavailable"})

  if chg_resp.status_code == 402:
    # Грошей не вистачає — повертаємо зарезервований товар на Склад
    try:
      requests.post(
          f"{WAREHOUSE_URL}/release",
          json={"product": req.product, "qty": req.qty},
          timeout=5,
      )
    except requests.RequestException:
      pass
    _save_order(order_id, req.user, req.product, req.qty, total_amount, "FAILED")
    return JSONResponse(
        status_code=402, content={"error": "insufficient_funds"}
    )

  if chg_resp.status_code >= 500:
    try:
      requests.post(
          f"{WAREHOUSE_URL}/release",
          json={"product": req.product, "qty": req.qty},
          timeout=5,
      )
    except requests.RequestException:
      pass
    return JSONResponse(status_code=503, content={"error": "service_unavailable"})

  # 3. Фіксуємо замовлення зі статусом CONFIRMED та записуємо чек у S3
  _save_order(
      order_id, req.user, req.product, req.qty, total_amount, "CONFIRMED"
  )
  receipt = {
      "order_id": order_id,
      "user": req.user,
      "product": req.product,
      "qty": req.qty,
      "amount": total_amount,
      "status": "CONFIRMED",
      "timestamp": datetime.now(timezone.utc).isoformat(),
  }
  _upload_receipt(receipt)

  return {"order_id": order_id, "status": "CONFIRMED"}


@app.get("/orders/{order_id}")
def get_order(order_id: str):
  conn = _connect(DB_NAME)
  try:
    with conn.cursor() as cur:
      cur.execute(
          """
                SELECT order_id, user_id, product_id, qty, status
                FROM orders WHERE order_id = %s;
                """,
          (order_id,),
      )
      row = cur.fetchone()
      if not row:
        raise HTTPException(status_code=404, detail="order_not_found")
      return {
          "order_id": row[0],
          "user": row[1],
          "product": row[2],
          "qty": row[3],
          "status": row[4],
      }
  finally:
    conn.close()


@app.get("/state")
def get_state():
  try:
    stock_data = requests.get(f"{WAREHOUSE_URL}/stock", timeout=5).json()
    balances_data = requests.get(f"{BANK_URL}/balances", timeout=5).json()
  except requests.RequestException:
    return JSONResponse(status_code=503, content={"error": "service_unavailable"})

  counts = {"CONFIRMED": 0, "FAILED": 0, "PENDING": 0}
  conn = _connect(DB_NAME)
  try:
    with conn.cursor() as cur:
      cur.execute("SELECT status, COUNT(*) FROM orders GROUP BY status")
      for status, cnt in cur.fetchall():
        counts[status] = cnt
  finally:
    conn.close()

  return {
      "stock": stock_data.get("stock", {}),
      "balances": balances_data.get("balances", {}),
      "orders": counts,
  }


@app.post("/admin/reset")
def admin_reset():
  try:
    r1 = requests.post(f"{WAREHOUSE_URL}/reset", timeout=5)
    r2 = requests.post(f"{BANK_URL}/reset", timeout=5)
    r1.raise_for_status()
    r2.raise_for_status()
  except requests.RequestException:
    return JSONResponse(status_code=503, content={"error": "service_unavailable"})

  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE orders;")
  finally:
    conn.close()

  return {"status": "ok"}