"""Нагрузочная проверка против запущенного сервиса (python -m scripts.run_local).

  A. N пользователей, у каждого по 1 заказу на онлайн-билет (без квоты): все должны получить 201.
  B. N пользователей, у каждого по 1 заказу на офлайн-место при квоте Q: ровно Q заказов 201, остальные 422, перепродажи нет.
  C. N пользователей одновременно открывают свой заказ (просмотр): все 200.
  D. ожидание, пока воркер разберёт очередь событий.

Токены выпускаются здесь тем же секретом, что у сервиса (JWT_SECRET), чтобы не регистрировать 10000 аккаунтов через Identity.
Для квоты Q запустите сервис так:  OFFLINE_LIMIT=1000 python -m scripts.run_local
Запуск: python -m scripts.loadtest --users 10000 --concurrency 200 --quota 1000"""
import argparse
import os
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import requests
from requests.adapters import HTTPAdapter

from ticket_order.security import jwt_encode

SECRET = os.environ.get("JWT_SECRET", "demo-jwt-secret-change-me-0123456789abcdef")
local = threading.local()


def session():
    if not hasattr(local, "s"):
        local.s = requests.Session()
        local.s.mount("http://", HTTPAdapter(pool_connections=1, pool_maxsize=1))
    return local.s


def token(i):
    now = int(time.time())
    return jwt_encode({"sub": f"load-{i:06d}", "email": f"load{i}@load.test", "role": "participant", "iss": "conference-identity",
                       "aud": "ticket-order", "iat": now, "exp": now + 3600}, SECRET)


def timed(fn):
    t = time.perf_counter()
    try:
        status = fn()
    except Exception as exc:  # соединение отклонено, таймаут и т.д.
        status = type(exc).__name__
    return status, time.perf_counter() - t


def run(title, items, fn, concurrency):
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(lambda it: timed(lambda: fn(it)), items))
    wall = time.perf_counter() - t0
    lat = sorted(r[1] for r in results)
    statuses = Counter(r[0] for r in results)
    pct = lambda p: lat[min(len(lat) - 1, int(len(lat) * p))] * 1000
    print(f"\n[{title}] запросов: {len(results)}, параллельно: {concurrency}")
    print(f"  время: {wall:.1f} с, пропускная способность: {len(results) / wall:.0f} запросов/с")
    print(f"  задержка, мс: p50 {pct(0.50):.0f}, p95 {pct(0.95):.0f}, p99 {pct(0.99):.0f}, max {lat[-1] * 1000:.0f}")
    print(f"  ответы: {dict(sorted(statuses.items(), key=lambda kv: str(kv[0])))}")
    return statuses, results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("SERVICE_URL", "http://localhost:8000"))
    ap.add_argument("--users", type=int, default=10000)
    ap.add_argument("--concurrency", type=int, default=200)
    ap.add_argument("--quota", type=int, default=1000, help="квота офлайн-мест в каталоге (OFFLINE_LIMIT сервиса)")
    a = ap.parse_args()
    base, users = a.base, range(a.users)
    tokens = [token(i) for i in users]
    hdr = lambda i: {"Authorization": "Bearer " + tokens[i]}
    print(f"сервис {base}; готово {len(tokens)} токенов")

    orders = {}

    def place(i, tariff):
        r = session().post(base + "/orders", headers=hdr(i), json={"edition_id": "conf-2026", "tariff_id": tariff, "quantity": 1}, timeout=60)
        if r.status_code == 201 and tariff == "online":
            orders[i] = r.json()["id"]
        return r.status_code

    sa, _ = run("A. 10000 заказов без квоты (онлайн)", list(users), lambda i: place(i, "online"), a.concurrency)
    sb, _ = run("B. 10000 заявок на офлайн-места при квоте %d" % a.quota, list(users), lambda i: place(i, "offline"), a.concurrency)
    accepted = sb.get(201, 0)
    print(f"  проверка квоты: принято {accepted}, ожидалось {a.quota} -> {'OK, перепродажи нет' if accepted == a.quota else 'ОШИБКА'}")

    def view(i):
        r = session().get(f"{base}/orders/{orders[i]}", headers=hdr(i), timeout=60)
        return r.status_code
    run("C. просмотр заказа 10000 пользователями", [i for i in users if i in orders], view, a.concurrency)

    t0 = time.time()
    while time.time() - t0 < 300:
        h = session().get(base + "/health/ready", timeout=10).json()
        if h["outbox_pending"] == 0:
            break
        time.sleep(0.5)
    print(f"\n[D. очередь событий] разобрана за {time.time() - t0:.1f} с после окончания нагрузки; в очереди: {h['outbox_pending']}, мёртвых: {h['outbox_dead']}")
    print(f"  кэш каталога: попаданий {h['catalog_cache_hits']}, промахов {h['catalog_cache_misses']}")


if __name__ == "__main__":
    main()
