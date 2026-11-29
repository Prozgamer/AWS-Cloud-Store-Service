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
DB_NAME = os.getenv("DB_NAME", "bank")


def _connect(dbname: str):
  return psycopg2.connect(
      host=DB_HOST,
      port=DB_PORT,
      user=DB_USER,
      password=DB_PASSWORD,
      dbname=dbname,
  )


def init_db():
  # Створюємо базу bank за потреби
  sys_conn = _connect("postgres")
  sys_conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
  with sys_conn.cursor() as cur:
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,))
    if not cur.fetchone():
      cur.execute(f'CREATE DATABASE "{DB_NAME}"')
  sys_conn.close()

  # Створюємо таблицю рахунків та початкові баланси u1..u20 (по 1500 грн)
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute("""
                    CREATE TABLE IF NOT EXISTS accounts (
                        user_id VARCHAR(32) PRIMARY KEY,
                        balance INT NOT NULL CHECK (balance >= 0)
                    );
                """)
        for i in range(1, 21):
          cur.execute(
              """
                            INSERT INTO accounts (user_id, balance)
                            VALUES (%s, 1500)
                            ON CONFLICT (user_id) DO NOTHING;
                            """,
              (f"u{i}",),
          )
  finally:
    conn.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
  init_db()
  yield


app = FastAPI(title="Bank Service", lifespan=lifespan)


class ChargeRequest(BaseModel):
  user: str
  amount: int = Field(gt=0)


class RefundRequest(BaseModel):
  user: str
  amount: int = Field(gt=0)


@app.post("/charge")
def charge_user(req: ChargeRequest):
  # Атомарне списання коштів лише за умови достатнього балансу
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE accounts
            SET balance = balance - %s
            WHERE user_id = %s AND balance >= %s
            RETURNING balance;
            """,
            (req.amount, req.user, req.amount),
        )
        updated = cur.fetchone()
        if not updated:
          raise HTTPException(status_code=402, detail="insufficient_funds")
        return {"status": "charged", "balance": updated[0]}
  finally:
    conn.close()


@app.post("/refund")
def refund_user(req: RefundRequest):
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE accounts
            SET balance = balance + %s
            WHERE user_id = %s
            RETURNING balance;
            """,
            (req.amount, req.user),
        )
        updated = cur.fetchone()
        if not updated:
          raise HTTPException(status_code=404, detail="user_not_found")
        return {"status": "refunded", "balance": updated[0]}
  finally:
    conn.close()


@app.get("/balances")
def get_balances():
  conn = _connect(DB_NAME)
  try:
    with conn.cursor() as cur:
      cur.execute("SELECT user_id, balance FROM accounts ORDER BY user_id")
      rows = cur.fetchall()
      return {"balances": {r[0]: r[1] for r in rows}}
  finally:
    conn.close()


@app.post("/reset")
def reset_accounts():
  # Повертаємо рахунки u1..u20 до початкового балансу 1500 грн
  conn = _connect(DB_NAME)
  try:
    with conn:
      with conn.cursor() as cur:
        for i in range(1, 21):
          cur.execute(
              """
                            INSERT INTO accounts (user_id, balance)
                            VALUES (%s, 1500)
                            ON CONFLICT (user_id)
                            DO UPDATE SET balance = EXCLUDED.balance;
                            """,
              (f"u{i}",),
          )
    return {"status": "ok"}
  finally:
    conn.close()