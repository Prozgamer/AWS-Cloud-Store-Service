from concurrent.futures import ThreadPoolExecutor
import json
import os
import sys
import urllib.error
import urllib.request

BASE_URL = os.getenv("SHOP_URL", "")
if not BASE_URL and os.path.exists(".deploy_state.env"):
  for line in open(".deploy_state.env", encoding="utf-8"):
    if line.startswith("SHOP_PUBLIC_IP="):
      BASE_URL = f"http://{line.split('=', 1)[1].strip()}:8080"
BASE_URL = (BASE_URL or "http://localhost:8080").rstrip("/")


def send_raw(method: str, path: str, raw_json: str | None = None):
  """Відправляє простий HTTP-запит до Shop і повертає (status, body)."""
  url = f"{BASE_URL}{path}"
  data = raw_json.encode("utf-8") if raw_json is not None else None
  headers = {"Content-Type": "application/json"} if raw_json is not None else {}
  req = urllib.request.Request(url, data=data, headers=headers, method=method)
  try:
    with urllib.request.urlopen(req, timeout=15) as resp:
      return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
  except urllib.error.HTTPError as e:
    return e.code, json.loads(e.read().decode("utf-8") or "{}")


def run_parallel_raw(raw_requests: list[tuple[str, str, str]]):
  """Запускає список простих запитів (method, path, raw_json) паралельно."""
  with ThreadPoolExecutor(max_workers=len(raw_requests)) as pool:
    futures = [
        pool.submit(send_raw, method, path, raw_json)
        for method, path, raw_json in raw_requests
    ]
    return [f.result() for f in futures]


def set_warehouse_mode(warehouse_mode: str | None):
  if not warehouse_mode:
    return
  print(f"POST {BASE_URL}/admin/warehouse-mode?mode={warehouse_mode}")
  print("Режим Складу:", send_raw("POST", f"/admin/warehouse-mode?mode={warehouse_mode}", None))


def run_scenario_11():
  print("\n=== 1.1 Звичайна покупка ===")
  send_raw("POST", "/admin/reset", None)

  path = "/orders"
  body = '{"user": "u1", "product": "p1", "qty": 1}'
  print(f"POST {BASE_URL}{path} | {body}")
  print("Відповідь:", send_raw("POST", path, body))
  print("GET /state:", send_raw("GET", "/state", None)[1])


def run_scenario_12(mode: str):
  label = "НАЇВНИЙ (SELECT + 0.2s + UPDATE)" if mode == "naive" else "АТОМАРНИЙ (UPDATE ... WHERE qty >= qty)"
  print(f"\n=== 1.2 Розпродаж — {label} ===")
  send_raw("POST", "/admin/reset", None)

  state_before = send_raw("GET", "/state", None)[1]
  bal_before = state_before.get("balances", {})

  requests_12 = [
      ("POST", "/orders", f'{{"user": "u{i}", "product": "p1", "qty": 1}}')
      for i in range(1, 21)
  ]
  print(f"20 паралельних запитів: POST {BASE_URL}/orders | приклад: {requests_12[0][2]}")

  res_12 = run_parallel_raw(requests_12)
  state_after = send_raw("GET", "/state", None)[1]
  bal_after = state_after.get("balances", {})

  cnt_201 = sum(1 for status, _ in res_12 if status == 201)
  cnt_409 = sum(1 for status, _ in res_12 if status == 409)
  cnt_other = len(res_12) - cnt_201 - cnt_409
  stock_p1 = state_after.get("stock", {}).get("p1")
  spent_total = sum(
      max(0, bal_before.get(u, 0) - bal_after.get(u, 0)) for u in bal_before
  )

  print(f"Підсумок [{mode}]: 201={cnt_201}, 409={cnt_409}, інші={cnt_other}, залишок p1={stock_p1}, списано={spent_total} грн")
  print("GET /state:", state_after)


def run_scenario_13():
  print("\n=== 1.3 Подвійне натискання (2 запити від u1) ===")
  send_raw("POST", "/admin/reset", None)

  reqs = [
      ("POST", "/orders", '{"user": "u1", "product": "p1", "qty": 1}'),
      ("POST", "/orders", '{"user": "u1", "product": "p1", "qty": 1}'),
  ]
  print(f"2 паралельні запити: POST {BASE_URL}/orders | {reqs[0][2]}")
  print("Відповіді:", run_parallel_raw(reqs))
  print("GET /state:", send_raw("GET", "/state", None)[1])


def main():
  mode = "atomic"
  only = "all"
  warehouse_mode = None
  args = sys.argv[1:]
  i = 0
  while i < len(args):
    if args[i] == "--mode" and i + 1 < len(args):
      mode = args[i + 1]
      i += 2
    elif args[i] == "--only" and i + 1 < len(args):
      only = args[i + 1]
      i += 2
    elif args[i] == "--warehouse-mode" and i + 1 < len(args):
      warehouse_mode = args[i + 1]
      i += 2
    else:
      i += 1

  set_warehouse_mode(warehouse_mode)

  if only == "all":
    run_scenario_11()
    run_scenario_12(mode)
    run_scenario_13()
  elif only == "1.1":
    run_scenario_11()
  elif only == "1.2":
    run_scenario_12(mode)
  elif only == "1.3":
    run_scenario_13()


if __name__ == "__main__":
  main()