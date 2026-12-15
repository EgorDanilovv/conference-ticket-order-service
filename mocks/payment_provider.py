"""Мок платёжного провайдера. Запуск: python -m mocks.payment_provider (порт 8102).

Сценарии webhook (POST /admin/payments/<id>/webhook {"scenario": ...}):
  success, duplicate, stale_pending, pending, failed, wrong_amount
Недоступность провайдера: POST /admin/availability {"available": false}."""
import json
import os
import uuid

import requests
from flask import Flask, jsonify, request

from ticket_order.security import sign_webhook


def create_app(webhook_url=None, sender=None, webhook_secret=None):
    app = Flask(__name__)
    url = webhook_url or os.environ.get("SERVICE_WEBHOOK_URL", "http://localhost:8000/payments/webhook")
    secret = webhook_secret if webhook_secret is not None else os.environ.get("WEBHOOK_SECRET", "")
    st = {"available": True, "payments": {}, "by_key": {}, "refunds": {}}

    def send(payload):
        if sender:
            return sender(payload)
        raw = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if secret:
            headers["X-Signature"] = sign_webhook(secret, raw)  # подлинность сообщения провайдера
        try:
            r = requests.post(url, data=raw, headers=headers, timeout=5)
            return {"status": r.status_code, "body": r.json()}
        except requests.RequestException as exc:
            return {"status": None, "error": str(exc)}

    @app.post("/payments")
    def create():
        if not st["available"]:
            return jsonify({"error": "provider unavailable"}), 503
        key = request.headers.get("Idempotency-Key") or str(uuid.uuid4())
        if key in st["by_key"]:
            return jsonify(st["payments"][st["by_key"][key]]), 200
        d = request.get_json(silent=True) or {}
        pid = "pay_" + uuid.uuid4().hex[:12]
        st["payments"][pid] = {"provider_payment_id": pid, "status": "pending", "order_id": d.get("order_id"),
                               "amount_minor": d.get("amount_minor"), "currency": d.get("currency", "RUB"),
                               "pay_url": f"https://pay.example.test/{pid}"}
        st["by_key"][key] = pid
        return jsonify(st["payments"][pid]), 201

    @app.get("/payments/<pid>")
    def get(pid):
        p = st["payments"].get(pid)
        return (jsonify(p), 200) if p else (jsonify({"error": "not found"}), 404)

    @app.post("/payments/<pid>/refunds")
    def refund(pid):
        if not st["available"]:
            return jsonify({"error": "provider unavailable"}), 503
        if pid not in st["payments"]:
            return jsonify({"error": "not found"}), 404
        d = request.get_json(silent=True) or {}
        rid = d.get("refund_id") or request.headers.get("Idempotency-Key")
        st["refunds"].setdefault(rid, {"refund_id": rid, "payment_id": pid, "amount_minor": d.get("amount_minor"), "status": "succeeded"})
        return jsonify(st["refunds"][rid]), 200

    @app.post("/admin/availability")
    def availability():
        st["available"] = bool((request.get_json(silent=True) or {}).get("available", True))
        return jsonify({"available": st["available"]})

    @app.get("/admin/state")
    def state():
        return jsonify({"available": st["available"], "payments": list(st["payments"].values()), "refunds": list(st["refunds"].values())})

    @app.post("/admin/payments/<pid>/webhook")
    def webhook(pid):
        p = st["payments"].get(pid)
        if not p:
            return jsonify({"error": "not found"}), 404
        sc = (request.get_json(silent=True) or {}).get("scenario", "success")
        def msg(status, amount=None, event_id=None):
            return {"event_id": event_id or str(uuid.uuid4()), "provider_payment_id": pid, "status": status,
                    "amount_minor": p["amount_minor"] if amount is None else amount, "currency": p["currency"]}
        sent = []
        if sc == "success":
            sent = [msg("succeeded")]
        elif sc == "duplicate":
            m = msg("succeeded"); sent = [m, m]
        elif sc == "stale_pending":
            sent = [msg("succeeded"), msg("pending")]
        elif sc == "pending":
            sent = [msg("pending")]
        elif sc == "failed":
            sent = [msg("failed")]
        elif sc == "wrong_amount":
            sent = [msg("succeeded", amount=p["amount_minor"] - 1)]
        else:
            return jsonify({"error": "unknown scenario"}), 400
        if sc in ("success", "duplicate", "stale_pending", "wrong_amount"):
            p["status"] = "succeeded"
        return jsonify({"scenario": sc, "deliveries": [{"message": m, "response": send(m)} for m in sent]})

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", "8102")))
