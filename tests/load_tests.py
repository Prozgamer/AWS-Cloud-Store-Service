from concurrent.futures import ThreadPoolExecutor
import json
import os
import sys
import urllib.error
import urllib.request

# Беремо адресу магазину з .deploy_state.env або змінної SHOP_URL
BASE_URL = os.getenv("SHOP_URL", "")
if not BASE_URL and os.path.exists(".deploy_state.env"):
  for line in open(".deploy_state.env", encoding="utf-8"):
    if line.startswith("SHOP_PUBLIC_IP="):
      BASE_URL = f"http://{line.split('=', 1)[1].strip()}:8080"
BASE_URL = (BASE_URL or "http://localhost:8080").rstrip("/")

NAIVE_CACHE_FILE = ".naive_12.json"


def send_raw(method: str, path: str, raw_json: str | None = None):
  """Відправляє явно сформований HTTP-запит (URL, заголовки, сирий JSON-рядок)."""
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
  """Запускає список явно сформованих (method, path, raw_json) одночасно."""
  with ThreadPoolExecutor(max_workers=len(raw_requests)) as pool:
    futures = [
        pool.submit(send_raw, method, path, raw_json)
        for method, path, raw_json in raw_requests
    ]
    return [f.result() for f in futures]


def run_scenario_11():
  print("=== 1.1 Звичайна покупка ===")
  send_raw("POST", "/admin/reset", None)

  req_11_method = "POST"
  req_11_path = "/orders"
  req_11_body = '{"user": "u1", "product": "p1", "qty": 1}'
  print(f"Запит: {req_11_method} {BASE_URL}{req_11_path} | body={req_11_body}")

  res_11 = send_raw(req_11_method, req_11_path, req_11_body)
  state_11 = send_raw("GET", "/state", None)[1]
  print("Відповідь:", res_11)
  print("GET /state:", state_11)


def run_scenario_12(mode: str):
  """mode: 'naive' (спершу SELECT + 0.2s + UPDATE) або 'atomic' (атомарний UPDATE)."""
  label = "НАЇВНИЙ (SELECT + 0.2s + UPDATE)" if mode == "naive" else "АТОМАРНИЙ (UPDATE ... WHERE qty >= qty)"
  print(f"\n=== 1.2 Розпродаж — {label} ===")
  send_raw("POST", "/admin/reset", None)

  state_before = send_raw("GET", "/state", None)[1]
  bal_before = state_before.get("balances", {})

  requests_12 = [
      ("POST", "/orders", f'{{"user": "u{i}", "product": "p1", "qty": 1}}')
      for i in range(1, 21)
  ]
  print(f"Приклад запиту (1 із 20): POST {BASE_URL}/orders | body={requests_12[0][2]}")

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

  metrics = {
      "mode": mode,
      "ok_201": cnt_201,
      "conflict_409": cnt_409,
      "other": cnt_other,
      "stock_p1": stock_p1,
      "spent_total": spent_total,
  }
  print(f"Результат [{mode}]: 201={cnt_201}, 409={cnt_409}, інші={cnt_other}, залишок p1={stock_p1}, списано={spent_total} грн")
  print("GET /state:", state_after)

  if mode == "naive":
    with open(NAIVE_CACHE_FILE, "w", encoding="utf-8") as f:
      json.dump(metrics, f, ensure_ascii=False, indent=2)
    print(f"Збережено наївний результат у {NAIVE_CACHE_FILE}. Тепер увімкни NAIVE_MODE=0 на Складі, перезапусти службу та запусти з --mode atomic.")
    return metrics, None

  naive_metrics = None
  if os.path.exists(NAIVE_CACHE_FILE):
    with open(NAIVE_CACHE_FILE, "r", encoding="utf-8") as f:
      naive_metrics = json.load(f)
    print("\n--- Порівняння 1.2: Наївний vs Атомарний ---")
    print(f"{'Режим':<10} | {'201':<4} | {'409':<4} | {'Залишок p1':<10} | {'Списано, грн'}")
    print("-" * 58)
    print(
        f"{'naive':<10} | {naive_metrics['ok_201']:<4} | {naive_metrics['conflict_409']:<4} | "
        f"{str(naive_metrics['stock_p1']):<10} | {naive_metrics['spent_total']}"
    )
    print(
        f"{'atomic':<10} | {metrics['ok_201']:<4} | {metrics['conflict_409']:<4} | "
        f"{str(metrics['stock_p1']):<10} | {metrics['spent_total']}"
    )

  return naive_metrics, metrics


def run_scenario_13():
  print("\n=== 1.3 Подвійне натискання (2 запити від u1) ===")
  send_raw("POST", "/admin/reset", None)

  req_13_a = ("POST", "/orders", '{"user": "u1", "product": "p1", "qty": 1}')
  req_13_b = ("POST", "/orders", '{"user": "u1", "product": "p1", "qty": 1}')
  print(f"Запит 1: {req_13_a[0]} {BASE_URL}{req_13_a[1]} | body={req_13_a[2]}")
  print(f"Запит 2: {req_13_b[0]} {BASE_URL}{req_13_b[1]} | body={req_13_b[2]}")

  res_13 = run_parallel_raw([req_13_a, req_13_b])
  print("Відповіді:", res_13)
  print("GET /state:", send_raw("GET", "/state", None)[1])


def main():
  mode = "atomic"
  only = "all"
  args = sys.argv[1:]
  i = 0
  while i < len(args):
    if args[i] == "--mode" and i + 1 < len(args):
      mode = args[i + 1]
      i += 2
    elif args[i] == "--only" and i + 1 < len(args):
      only = args[i + 1]
      i += 2
    else:
      i += 1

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