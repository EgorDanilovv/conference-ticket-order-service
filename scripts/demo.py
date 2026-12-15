"""Сценарий демо против запущенного сервиса. Запуск: python -m scripts.demo
Адреса: SERVICE_URL (8000), PAYMENT_MOCK_URL (8102)."""
import os
import sys
import threading
import time

import requests

SVC = os.environ.get("SERVICE_URL", "http://localhost:8000")
PAY = os.environ.get("PAYMENT_MOCK_URL", "http://localhost:8102")
ORG = "ООО Ромашка"
PASSWORD = "correct horse battery 42"
SUPPORT_LOGIN = (os.environ.get("DEMO_SUPPORT_EMAIL", "support@demo.test"), os.environ.get("DEMO_SUPPORT_PASSWORD", "Support-demo-2026!"))


def call(method, path, headers, **kw):
    return requests.request(method, SVC + path, headers=headers, timeout=10, **kw)


def token(email, password=PASSWORD, org=None, register=True):
    if register:
        r = requests.post(SVC + "/auth/register", json={"email": email, "password": password, "organization": org}, timeout=10)
        if r.status_code not in (201, 409):
            sys.exit(f"регистрация не удалась: {r.status_code} {r.text}")
    r = requests.post(SVC + "/auth/login", json={"email": email, "password": password}, timeout=10)
    if r.status_code != 200:
        sys.exit(f"вход не удался: {r.status_code} {r.text}")
    return {"Authorization": "Bearer " + r.json()["access_token"]}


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
    suffix = str(int(time.time()))[-6:]
    step("0. Вход: покупатель, пять сотрудников и поддержка получают токены")
    buyer = token(f"buyer{suffix}@romashka.test", org=ORG)
    emps = {n: (f"emp{n}-{suffix}@romashka.test", token(f"emp{n}-{suffix}@romashka.test")) for n in range(1, 6)}
    support = token(*SUPPORT_LOGIN, register=False)
    show("роли", "покупатель, сотрудники (participant), поддержка (support)")
    show("без токена", f"GET /orders -> {requests.get(SVC + '/orders', timeout=10).status_code}")

    step("1. Покупатель от компании оформляет заказ на 3 офлайн-места")
    r = call("POST", "/orders", {**buyer, "Idempotency-Key": "demo-" + suffix},
             json={"edition_id": "conf-2026", "tariff_id": "offline", "quantity": 3, "organization": ORG})
    if r.status_code != 201:
        sys.exit(f"заказ не создан: {r.status_code} {r.text}")
    order = r.json()
    show("заказ", f"{order['id']} статус {order['status']}, сумма {order['total_minor']/100:.2f} {order['currency']}")
    show("бронь", f"{order['reservation']['status']} до {order['reservation']['expires_at']}")
    show("платёж", order["payment"]["status"])
    show("счёт", call("POST", f"/orders/{order['id']}/invoice", buyer).json()["number"])

    step("2. Провайдер присылает подтверждение дважды, затем запоздавшее «ожидание»")
    pid = order["payment"]["provider_payment_id"]
    for sc in ("duplicate", "stale_pending"):
        out = requests.post(f"{PAY}/admin/payments/{pid}/webhook", json={"scenario": sc}, timeout=10).json()
        show(sc, [d["response"]["body"].get("result", d["response"]["body"].get("title")) for d in out["deliveries"]])
    forged = requests.post(SVC + "/payments/webhook", json={"event_id": "forged-1", "provider_payment_id": pid, "status": "succeeded"}, timeout=10)
    show("поддельный webhook без подписи", f"{forged.status_code} (отклонён)")

    step("3. Выпущено ровно 3 билета, бронь превратилась в продажу")
    tickets = wait(lambda: call("GET", f"/orders/{order['id']}/tickets", buyer).json()["tickets"] or None, "выпуск билетов")
    show("билетов", len(tickets))
    show("бронь", call("GET", f"/orders/{order['id']}", buyer).json()["reservation"]["status"])

    step("4. Пятеро сотрудников одновременно принимают три места")
    invs = {n: call("POST", f"/orders/{order['id']}/invitations", buyer, json={"invitee_contact": email}).json() for n, (email, _) in emps.items()}
    results = {}

    def accept(n):
        results[n] = call("POST", f"/invitations/{invs[n]['id']}/accept", emps[n][1]).status_code
    ts = [threading.Thread(target=accept, args=(n,)) for n in emps]
    [t.start() for t in ts]
    [t.join() for t in ts]
    show("ответы (200 — место получено, 409 — свободных мест нет)", dict(sorted(results.items())))
    show("свободных мест", call("GET", f"/orders/{order['id']}/tickets", buyer).json()["free_seats"])

    step("5. Замена участника до использования билета")
    winner = next(n for n, c in results.items() if c == 200)
    mine = call("GET", "/me/tickets", emps[winner][1]).json()[0]
    rep = call("POST", f"/tickets/{mine['id']}/replace", buyer, json={"invitee_contact": f"new{suffix}@romashka.test"})
    show("новое приглашение", rep.json()["status"])
    show("прежний владелец видит билетов", len(call("GET", "/me/tickets", emps[winner][1]).json()))
    show("поддержка из чужого токена", f"{call('GET', '/support/payments', emps[winner][1]).status_code} (нужна роль support)")

    step("6. Возврат одного билета, провайдер временно недоступен")
    other = next(n for n, c in results.items() if c == 200 and n != winner)
    ticket = call("GET", "/me/tickets", emps[other][1]).json()[0]
    case = call("POST", f"/tickets/{ticket['id']}/refund-requests", buyer, json={"reason": "сотрудник не едет"}).json()
    requests.post(f"{PAY}/admin/availability", json={"available": False}, timeout=5)
    call("POST", f"/support/refund-cases/{case['id']}/decision", support, json={"decision": "approve", "reason": "согласовано"})
    time.sleep(1.5)
    show("билет", call("GET", f"/tickets/{ticket['id']}", emps[other][1]).json()["status"] + " (доступ закрыт сразу)")
    show("возврат при сбое провайдера", call("GET", f"/refund-cases/{case['id']}", buyer).json()["status"] + " (деньги ждут)")
    requests.post(f"{PAY}/admin/availability", json={"available": True}, timeout=5)
    wait(lambda: call("GET", f"/refund-cases/{case['id']}", buyer).json()["status"] == "EXECUTED", "выполнение возврата", 20)
    show("после восстановления провайдера", "EXECUTED")

    step("7. Сага заказа: шаги и состояния (роль поддержки)")
    tl = call("GET", f"/support/orders/{order['id']}/timeline", support).json()
    show("состояние", tl["state"])
    print("  шаги: " + " → ".join(s["event"] for s in tl["steps"]))
    print("\nГотово.")


if __name__ == "__main__":
    main()
