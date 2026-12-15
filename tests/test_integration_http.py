"""Сервис, мок каталога и мок платёжного провайдера поднимаются как отдельные HTTP-серверы.
Проверяются настоящие HTTP-клиенты, вебхуки провайдера и повторы возврата при его недоступности."""
import os
import socket
import tempfile
import threading
import time
import unittest

from urllib.parse import quote

import requests
from werkzeug.serving import make_server

from mocks import catalog as mock_catalog
from mocks import payment_provider as mock_payment
from ticket_order.api import create_app
from ticket_order.config import Settings
from ticket_order.context import build_context
from ticket_order.worker import WorkerThread


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def serve(app, port):
    srv = make_server("127.0.0.1", port, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def wait_for(fn, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError("condition was not met in time")


class HttpIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cat_port, pay_port, svc_port = free_port(), free_port(), free_port()
        cls.cat, cls.pay = f"http://127.0.0.1:{cat_port}", f"http://127.0.0.1:{pay_port}"
        cls.svc = f"http://127.0.0.1:{svc_port}"
        cls.servers = [serve(mock_catalog.create_app(offline_limit=3), cat_port),
                       serve(mock_payment.create_app(webhook_url=cls.svc + "/payments/webhook", webhook_secret="whsec-integration"), pay_port)]
        settings = Settings(db_path=os.path.join(tempfile.mkdtemp(), "i.db"), catalog_url=cls.cat, payment_url=cls.pay,
                            auth_mode="headers", webhook_secret="whsec-integration", worker_interval_seconds=0.05, refund_backoff_base_seconds=0, refund_backoff_max_seconds=0)
        cls.ctx = build_context(settings)
        cls.servers.append(serve(create_app(cls.ctx), svc_port))
        cls.worker = WorkerThread(cls.ctx)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()
        for s in cls.servers:
            s.shutdown()

    BUYER = {"X-Account-Id": "buyer-1", "X-Account-Email": "buyer@corp.test", "X-Organization": quote("ООО Ромашка")}
    SUPPORT = {"X-Account-Id": "support-1", "X-Role": "support"}

    def api(self, method, path, headers=None, **kw):
        return requests.request(method, self.svc + path, headers=headers or self.BUYER, timeout=5, **kw)

    def place(self, qty, tariff="offline"):
        r = self.api("POST", "/orders", json={"edition_id": "conf-2026", "tariff_id": tariff, "quantity": qty, "organization": "ООО Ромашка"})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def provider_webhook(self, order, scenario):
        pid = order["payment"]["provider_payment_id"]
        return requests.post(f"{self.pay}/admin/payments/{pid}/webhook", json={"scenario": scenario}, timeout=5).json()

    def test_full_flow_with_duplicate_and_stale_webhooks(self):
        order = self.place(2, "online")
        out = self.provider_webhook(order, "stale_pending")  # успех, затем запоздавшее «ожидание»
        self.assertEqual([d["response"]["body"]["result"] for d in out["deliveries"]], ["confirmed", "ignored"])
        out = self.provider_webhook(order, "duplicate")
        self.assertEqual({d["response"]["body"]["result"] for d in out["deliveries"]}, {"ignored", "duplicate"})
        tickets = wait_for(lambda: self.api("GET", f"/orders/{order['id']}/tickets").json()["tickets"] or None)
        self.assertEqual(len(tickets), 2)
        time.sleep(0.3)
        self.assertEqual(len(self.api("GET", f"/orders/{order['id']}/tickets").json()["tickets"]), 2)

    def test_quota_enforced_through_catalog_mock(self):
        self.place(3, "offline")
        r = self.api("POST", "/orders", json={"edition_id": "conf-2026", "tariff_id": "offline", "quantity": 1})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["code"], "quota_exhausted")

    def test_refund_retries_after_provider_comes_back(self):
        order = self.place(1, "online")
        self.provider_webhook(order, "success")
        tickets = wait_for(lambda: self.api("GET", f"/orders/{order['id']}/tickets").json()["tickets"] or None)
        case = self.api("POST", f"/tickets/{tickets[0]['id']}/refund-requests", json={"reason": "r"}).json()
        requests.post(self.pay + "/admin/availability", json={"available": False}, timeout=5)
        try:
            self.api("POST", f"/support/refund-cases/{case['id']}/decision", self.SUPPORT, json={"decision": "approve", "reason": "ок"})
            time.sleep(0.4)
            self.assertEqual(self.api("GET", f"/refund-cases/{case['id']}").json()["status"], "APPROVED")  # деньги ждут
            self.assertEqual(self.api("GET", f"/tickets/{tickets[0]['id']}").json()["status"], "REFUNDED")
        finally:
            requests.post(self.pay + "/admin/availability", json={"available": True}, timeout=5)
        wait_for(lambda: self.api("GET", f"/refund-cases/{case['id']}").json()["status"] == "EXECUTED")
        state = requests.get(self.pay + "/admin/state", timeout=5).json()
        self.assertEqual(len([r for r in state["refunds"] if r["refund_id"] == case["id"]]), 1)

    def test_provider_outage_on_order_creation(self):
        requests.post(self.pay + "/admin/availability", json={"available": False}, timeout=5)
        try:
            order = self.place(1, "online")
            self.assertEqual(order["payment"]["status"], "NEW")
            self.assertEqual(self.api("POST", f"/orders/{order['id']}/payment").status_code, 503)
        finally:
            requests.post(self.pay + "/admin/availability", json={"available": True}, timeout=5)
        self.assertEqual(self.api("POST", f"/orders/{order['id']}/payment").json()["payment"]["status"], "PENDING")


if __name__ == "__main__":
    unittest.main()
