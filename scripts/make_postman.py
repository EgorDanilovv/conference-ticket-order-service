"""Генерирует docs/postman_collection.json (Postman Collection v2.1) с готовым сценарием и проверками.
Импорт: Postman -> Import -> файл. Либо импортируйте docs/openapi.yaml, Postman построит коллекцию сам."""
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def auth(var):
    if var is None:
        return {"type": "noauth"}
    return {"type": "bearer", "bearer": [{"key": "token", "value": "{{%s}}" % var, "type": "string"}]}


def req(name, method, path, body=None, token="token", expect=200, save=None, note=None, headers=None):
    tests = ["pm.test('status is %d', function () { pm.response.to.have.status(%d); });" % (expect, expect)]
    for var, expr in (save or {}).items():
        tests.append("pm.collectionVariables.set('%s', %s);" % (var, expr))
    item = {"name": name, "request": {
        "method": method, "auth": auth(token),
        "header": [{"key": "Content-Type", "value": "application/json"}] + [{"key": k, "value": v} for k, v in (headers or {}).items()],
        "url": {"raw": "{{baseUrl}}" + path, "host": ["{{baseUrl}}"], "path": [p for p in path.split("?")[0].split("/") if p]},
        "description": note or ""},
        "event": [{"listen": "test", "script": {"type": "text/javascript", "exec": tests}}]}
    if body is not None:
        item["request"]["body"] = {"mode": "raw", "raw": json.dumps(body, ensure_ascii=False, indent=2), "options": {"raw": {"language": "json"}}}
    return item


def folder(name, items):
    return {"name": name, "item": items}


JS_TOKEN = "pm.response.json().access_token"
collection = {
    "info": {"name": "Ticket & Order Service", "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
             "description": "Запустите сервис (python -m scripts.run_local) и выполняйте папки по порядку. Токены и идентификаторы сохраняются в переменные коллекции."},
    "auth": auth("token"),
    "variable": [
        {"key": "baseUrl", "value": "http://localhost:8000"},
        {"key": "buyer_email", "value": "buyer@company.test"}, {"key": "employee_email", "value": "employee@company.test"},
        {"key": "password", "value": "correct horse battery 42"},
        {"key": "support_email", "value": "support@demo.test"}, {"key": "support_password", "value": "Support-demo-2026!"},
        {"key": "token", "value": ""}, {"key": "emp_token", "value": ""}, {"key": "support_token", "value": ""},
        {"key": "order_id", "value": ""}, {"key": "ticket_id", "value": ""}, {"key": "invitation_id", "value": ""},
        {"key": "case_id", "value": ""}, {"key": "payment_id", "value": ""}],
    "item": [
        folder("0. Вход", [
            req("Регистрация покупателя", "POST", "/auth/register", {"email": "{{buyer_email}}", "password": "{{password}}", "organization": "ООО Ромашка"}, None, 201,
                note="Если почта уже занята, ответ 409: это нормально при повторном запуске."),
            req("Вход покупателя", "POST", "/auth/login", {"email": "{{buyer_email}}", "password": "{{password}}"}, None, 200, {"token": JS_TOKEN}),
            req("Регистрация сотрудника", "POST", "/auth/register", {"email": "{{employee_email}}", "password": "{{password}}"}, None, 201),
            req("Вход сотрудника", "POST", "/auth/login", {"email": "{{employee_email}}", "password": "{{password}}"}, None, 200, {"emp_token": JS_TOKEN}),
            req("Вход техподдержки", "POST", "/auth/login", {"email": "{{support_email}}", "password": "{{support_password}}"}, None, 200, {"support_token": JS_TOKEN}),
        ]),
        folder("1. Заказ и оплата", [
            req("Оформить заказ на 2 офлайн-места", "POST", "/orders", {"edition_id": "conf-2026", "tariff_id": "offline", "quantity": 2, "organization": "ООО Ромашка"},
                "token", 201, {"order_id": "pm.response.json().id"}, headers={"Idempotency-Key": "{{$guid}}"}),
            req("Состояние заказа и брони", "GET", "/orders/{{order_id}}"),
            req("Выставить счёт", "POST", "/orders/{{order_id}}/invoice", {}),
            req("Оплата: провайдер шлёт webhook (демо)", "POST", "/demo/simulate-payment", {"order_id": "{{order_id}}", "scenario": "success"}),
            req("Билеты заказа", "GET", "/orders/{{order_id}}/tickets", save={"ticket_id": "pm.response.json().tickets[0].id"}),
        ]),
        folder("2. Места", [
            req("Пригласить сотрудника", "POST", "/orders/{{order_id}}/invitations", {"invitee_contact": "{{employee_email}}"}, "token", 201,
                {"invitation_id": "pm.response.json().id"}),
            req("Сотрудник принимает приглашение", "POST", "/invitations/{{invitation_id}}/accept", {}, "emp_token", 200, {"ticket_id": "pm.response.json().id"}),
            req("Мои билеты (сотрудник)", "GET", "/me/tickets", token="emp_token"),
            req("Заменить участника", "POST", "/tickets/{{ticket_id}}/replace", {"invitee_contact": "new.employee@company.test"}, "token", 201),
        ]),
        folder("3. Возврат", [
            req("Запросить возврат по билету", "POST", "/tickets/{{ticket_id}}/refund-requests", {"reason": "сотрудник не едет"}, "token", 201, {"case_id": "pm.response.json().id"}),
            req("Поддержка одобряет возврат", "POST", "/support/refund-cases/{{case_id}}/decision", {"decision": "approve", "reason": "согласовано"}, "support_token"),
            req("Состояние возврата", "GET", "/refund-cases/{{case_id}}"),
            req("Сага заказа (поддержка)", "GET", "/support/orders/{{order_id}}/timeline", token="support_token"),
        ]),
        folder("4. Ошибки и защита (ожидаемые отказы)", [
            req("Без токена: 401", "GET", "/orders", token=None, expect=401),
            req("Токен покупателя на эндпоинте поддержки: 403", "GET", "/support/payments", expect=403),
            req("Количество 0: 422", "POST", "/orders", {"edition_id": "conf-2026", "tariff_id": "online", "quantity": 0}, expect=422),
            req("Инъекция в идентификаторе: 422", "POST", "/orders", {"edition_id": "'; DROP TABLE orders_orders; --", "tariff_id": "online", "quantity": 1}, expect=422),
            req("Инъекция в тексте сохраняется как текст: 201", "POST", "/orders", {"edition_id": "conf-2026", "tariff_id": "online", "quantity": 1, "organization": "' OR '1'='1"}, expect=201),
            req("Webhook без подписи: 401", "POST", "/payments/webhook", {"event_id": "forged-1", "provider_payment_id": "pay_x", "status": "succeeded"}, token=None, expect=401),
            req("Чужой заказ: 404", "GET", "/orders/{{order_id}}", token="emp_token", expect=404),
            req("Квота исчерпана: 422 (после исчерпания мест)", "POST", "/orders", {"edition_id": "conf-2026", "tariff_id": "offline", "quantity": 100}, expect=422),
        ]),
        folder("5. Сбои оплаты (демо)", [
            req("Новый заказ", "POST", "/orders", {"edition_id": "conf-2026", "tariff_id": "online", "quantity": 1}, "token", 201, {"order_id": "pm.response.json().id"}),
            req("Сумма не совпала: платёж уходит на разбор", "POST", "/demo/simulate-payment", {"order_id": "{{order_id}}", "scenario": "wrong_amount"}),
            req("Платежи на разборе (поддержка)", "GET", "/support/payments?status=UNDER_REVIEW", token="support_token", save={"payment_id": "pm.response.json()[0].id"}),
            req("Поддержка разбирает платёж", "POST", "/support/payments/{{payment_id}}/resolve", {"decision": "refund", "reason": "сумма не совпала"}, "support_token"),
        ]),
        folder("6. Служебное", [
            req("Готовность и очередь событий", "GET", "/health/ready", token=None),
            req("Журнал событий (поддержка)", "GET", "/support/events?limit=20", token="support_token"),
        ]),
    ]}
path = os.path.join(ROOT, "docs", "postman_collection.json")
json.dump(collection, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("записано", path, "запросов:", sum(len(f["item"]) for f in collection["item"]))
