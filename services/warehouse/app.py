import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
import psycopg2
from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT

DB_HOST = os.environ["DB_HOST"]
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_USER = os.environ["DB_USER"]
DB_PASSWORD = os.environ["DB_PASSWORD"]
DB_NAME = os.getenv("DB_NAME", "warehouse")

# Додаємо можливість вмикати «наївний» режим (SELECT + пауза + UPDATE) для сценарію 1.2
NAIVE_MODE = os.getenv("NAIVE_MODE", "0") == "1"


def _connect(dbname: str):
  conn = psycopg2.connect(
      host=DB_HOST,
      port=DB_PORT,
      user=DB_USER,
      password=DB_PASSWORD,
      dbname=dbname,
  )
  return conn


def init_db():
  # Підключаємося до службової бази postgres, щоб створити базу сервісу за потреби
  sys_conn = _connect("postgres")
  sys_conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
  with sys_conn.cursor() as cur:
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,))
    if not cur.fetchone():
      cur.execute(f'CREATE DATABASE "{DB_NAME}"')
  sys_conn.close()

  # Створюємо таблицю залишків та заповнюємо початкові дані
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute("""
                    CREATE TABLE IF NOT EXISTS stock (
                        product_id VARCHAR(32) PRIMARY KEY,
                        name TEXT NOT NULL,
                        price INT NOT NULL,
                        qty INT NOT NULL CHECK (qty >= 0)
                    );
                """)
        cur.execute(
            """
                    INSERT INTO stock (product_id, name, price, qty)
                    VALUES ('p1', 'Зарядна станція', 1000, 10)
                    ON CONFLICT (product_id) DO NOTHING;
                """
        )
  finally:
    conn.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
  init_db()
  yield


app = FastAPI(title="Warehouse Service", lifespan=lifespan)


class ReserveRequest(BaseModel):
  product: str
  qty: int = Field(gt=0)


class ReleaseRequest(BaseModel):
  product: str
  qty: int = Field(gt=0)


@app.post("/reserve")
def reserve_item(req: ReserveRequest):
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        if NAIVE_MODE:
          # Наївний варіант (check-then-act) для демонстрації перепродажу в сценарії 1.2
          cur.execute(
              "SELECT qty FROM stock WHERE product_id = %s", (req.product,)
          )
          row = cur.fetchone()
          if not row or row[0] < req.qty:
            raise HTTPException(status_code=409, detail="out_of_stock")
          import time

          time.sleep(0.2)
          cur.execute(
              "UPDATE stock SET qty = qty - %s WHERE product_id = %s RETURNING qty",
              (req.qty, req.product),
          )
          updated = cur.fetchone()
          return {"status": "reserved", "remaining_qty": updated[0]}

        # Атомарна перевірка та списання в одному SQL-запиті (захист від гонок)
        cur.execute(
            """
            UPDATE stock
            SET qty = qty - %s
            WHERE product_id = %s AND qty >= %s
            RETURNING qty;
            """,
            (req.qty, req.product, req.qty),
        )
        updated = cur.fetchone()
        if not updated:
          raise HTTPException(status_code=409, detail="out_of_stock")
        return {"status": "reserved", "remaining_qty": updated[0]}
  finally:
    conn.close()


@app.post("/release")
def release_item(req: ReleaseRequest):
  # Повертаємо зарезервований товар, якщо оплата не пройшла
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE stock
            SET qty = qty + %s
            WHERE product_id = %s
            RETURNING qty;
            """,
            (req.qty, req.product),
        )
        updated = cur.fetchone()
        if not updated:
          raise HTTPException(status_code=404, detail="product_not_found")
        return {"status": "released", "remaining_qty": updated[0]}
  finally:
    conn.close()


@app.get("/stock")
def get_stock():
  conn = _connect(DB_NAME)
  try:
    with conn.cursor() as cur:
      cur.execute("SELECT product_id, qty, price FROM stock ORDER BY product_id")
      rows = cur.fetchall()
      return {
          "stock": {r[0]: r[1] for r in rows},
          "prices": {r[0]: r[2] for r in rows},
      }
  finally:
    conn.close()


@app.post("/reset")
def reset_stock():
  # Повертаємо склад до початкового стану: p1 — 10 шт. по 1000 грн
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute("""
                    INSERT INTO stock (product_id, name, price, qty)
                    VALUES ('p1', 'Зарядна станція', 1000, 10)
                    ON CONFLICT (product_id)
                    DO UPDATE SET name = EXCLUDED.name, price = EXCLUDED.price, qty = EXCLUDED.qty;
                """)
    return {"status": "ok"}
  finally:
    conn.close()