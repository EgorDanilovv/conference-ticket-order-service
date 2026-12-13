"""Сценарий демо против запущенного сервиса. Запуск: python -m scripts.demo
Адреса: SERVICE_URL (8000), PAYMENT_MOCK_URL (8102), CATALOG_MOCK_URL (8101)."""
import json
import os
import sys
import threading
import time
from urllib.parse import quote

import requests

SVC = os.environ.get("SERVICE_URL", "http://localhost:8000")
PAY = os.environ.get("PAYMENT_MOCK_URL", "http://localhost:8102")
ORG = "ООО Ромашка"
BUYER = {"X-Account-Id": "buyer-1", "X-Account-Email": "buyer@romashka.test", "X-Organization": quote(ORG)}
SUPPORT = {"X-Account-Id": "support-1", "X-Role": "support"}


def emp(n):
    return {"X-Account-Id": f"emp-{n}", "X-Account-Email": f"emp{n}@romashka.test"}


def call(method, path, headers=BUYER, **kw):
    return requests.request(method, SVC + path, headers=headers, timeout=10, **kw)


def step(title):
    print(f"\n=== {title}")


def show(label, value):
    print(f"  {label}: {value}")


def wait(fn, what, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    sys.exit(f"не дождались: {what}")


def main():
    suffix = str(int(time.time()))[-5:]
    step("1. Покупатель от компании оформляет заказ на 3 офлайн-места")
    r = call("POST", "/orders", json={"edition_id": "conf-2026", "tariff_id": "offline", "quantity": 3, "organization": ORG},
             headers={**BUYER, "Idempotency-Key": "demo-" + suffix})
    order = r.json()
    if r.status_code != 201:
        sys.exit(f"заказ не создан: {r.status_code} {r.text}")
    show("заказ", f"{order['id']} статус {order['status']}, сумма {order['total_minor']/100:.2f} {order['currency']}, оплатить до {order['pay_before']}")
    show("платёж", order["payment"]["status"])
    show("счёт", call("POST", f"/orders/{order['id']}/invoice").json()["number"])

    step("2. Провайдер присылает подтверждение дважды, затем запоздавшее «ожидание»")
    pid = order["payment"]["provider_payment_id"]
    for sc in ("duplicate", "stale_pending"):
        out = requests.post(f"{PAY}/admin/payments/{pid}/webhook", json={"scenario": sc}, timeout=10).json()
        show(sc, [d["response"]["body"]["result"] for d in out["deliveries"]])

    step("3. Выпущено ровно 3 билета")
    tickets = wait(lambda: call("GET", f"/orders/{order['id']}/tickets").json()["tickets"] or None, "выпуск билетов")
    show("билетов", len(tickets))

    step("4. Пятеро сотрудников одновременно принимают три места")
    invs = [call("POST", f"/orders/{order['id']}/invitations", json={"invitee_contact": f"emp{n}@romashka.test"}).json() for n in range(1, 6)]
    results = {}

    def accept(n, inv):
        results[n] = call("POST", f"/invitations/{inv['id']}/accept", emp(n)).status_code
    ts = [threading.Thread(target=accept, args=(n, inv)) for n, inv in enumerate(invs, 1)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    show("ответы (200 — место получено, 409 — свободных мест нет)", dict(sorted(results.items())))
    show("свободных мест", call("GET", f"/orders/{order['id']}/tickets").json()["free_seats"])

    step("5. Замена участника до использования билета")
    winner = next(n for n, c in results.items() if c == 200)
    mine = call("GET", "/me/tickets", emp(winner)).json()[0]
    rep = call("POST", f"/tickets/{mine['id']}/replace", json={"invitee_contact": f"new{suffix}@romashka.test"})
    show("новое приглашение", rep.json()["status"])
    show("прежний владелец видит билетов", len(call("GET", "/me/tickets", emp(winner)).json()))

    step("6. Возврат одного билета, провайдер временно недоступен")
    other = next(n for n, c in results.items() if c == 200 and n != winner)
    ticket = call("GET", "/me/tickets", emp(other)).json()[0]
    case = call("POST", f"/tickets/{ticket['id']}/refund-requests", json={"reason": "сотрудник не едет"}).json()
    requests.post(f"{PAY}/admin/availability", json={"available": False}, timeout=5)
    call("POST", f"/support/refund-cases/{case['id']}/decision", SUPPORT, json={"decision": "approve", "reason": "согласовано"})
    time.sleep(1.5)
    show("билет", call("GET", f"/tickets/{ticket['id']}", emp(other)).json()["status"] + " (доступ закрыт сразу)")
    show("возврат при сбое провайдера", call("GET", f"/refund-cases/{case['id']}").json()["status"] + " (деньги ждут)")
    requests.post(f"{PAY}/admin/availability", json={"available": True}, timeout=5)
    wait(lambda: call("GET", f"/refund-cases/{case['id']}").json()["status"] == "EXECUTED", "выполнение возврата", 20)
    show("после восстановления провайдера", "EXECUTED")
    show("остальные билеты заказа", [t["status"] for t in call("GET", f"/orders/{order['id']}/tickets").json()["tickets"]])

    step("7. Журнал событий (последние)")
    ev = call("GET", "/support/events?limit=12", SUPPORT).json()
    for e in reversed(ev):
        print(f"  {e['occurred_at']}  {e['type']}")
    print("\nГотово.")


if __name__ == "__main__":
    main()
