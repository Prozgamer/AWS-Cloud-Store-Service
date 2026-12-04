from concurrent.futures import ThreadPoolExecutor
import json
import os
import urllib.error
import urllib.request

# Беремо адресу магазину з .deploy_state.env або змінної SHOP_URL
BASE_URL = os.getenv("SHOP_URL", "")
if not BASE_URL and os.path.exists(".deploy_state.env"):
  for line in open(".deploy_state.env", encoding="utf-8"):
    if line.startswith("SHOP_PUBLIC_IP="):
      BASE_URL = f"http://{line.split('=', 1)[1].strip()}:8080"
BASE_URL = (BASE_URL or "http://localhost:8080").rstrip("/")


def send_raw(method: str, path: str, raw_json: str | None = None):
  """Відправляє явно сформований HTTP-запит (URL, заголовки, сирий JSON-рядок)."""
  url = f"{BASE_URL}{path}"
  data = raw_json.encode("utf-8") if raw_json is not None else None
  headers = {"Content-Type": "application/json"} if raw_json is not None else {}
  req = urllib.request.Request(url, data=data, headers=headers, method=method)
  try:
    with urllib.request.urlopen(req, timeout=10) as resp:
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


# Сценарій 1.1. Звичайна покупка (u1 купує 1 станцію p1)
print("=== 1.1 Звичайна покупка ===")
send_raw("POST", "/admin/reset", None)

req_11_method = "POST"
req_11_path = "/orders"
req_11_body = '{"user": "u1", "product": "p1", "qty": 1}'
print(f"Запит: {req_11_method} {BASE_URL}{req_11_path} | body={req_11_body}")

res_11 = send_raw(req_11_method, req_11_path, req_11_body)
print("Відповідь:", res_11)
print("GET /state:", send_raw("GET", "/state", None)[1])


# Сценарій 1.2. Розпродаж (20 одночасних запитів u1..u20 по 1 станції)
print("\n=== 1.2 Розпродаж (20 запитів u1..u20) ===")
send_raw("POST", "/admin/reset", None)

requests_12 = [
    ("POST", "/orders", f'{{"user": "u{i}", "product": "p1", "qty": 1}}')
    for i in range(1, 21)
]
print(f"Приклад запиту: POST {BASE_URL}/orders | body={requests_12[0][2]}")

res_12 = run_parallel_raw(requests_12)
print(
    "201:",
    sum(1 for status, _ in res_12 if status == 201),
    "| 409:",
    sum(1 for status, _ in res_12 if status == 409),
)
print("GET /state:", send_raw("GET", "/state", None)[1])



# Сценарій 1.3. Подвійне натискання (2 одночасні запити від u1)
print("\n=== 1.3 Подвійне натискання (2 запити від u1) ===")
send_raw("POST", "/admin/reset", None)

req_13_a = ("POST", "/orders", '{"user": "u1", "product": "p1", "qty": 1}')
req_13_b = ("POST", "/orders", '{"user": "u1", "product": "p1", "qty": 1}')
print(f"Запит 1: {req_13_a[0]} {BASE_URL}{req_13_a[1]} | body={req_13_a[2]}")
print(f"Запит 2: {req_13_b[0]} {BASE_URL}{req_13_b[1]} | body={req_13_b[2]}")

res_13 = run_parallel_raw([req_13_a, req_13_b])
print("Відповіді:", res_13)
print("GET /state:", send_raw("GET", "/state", None)[1])