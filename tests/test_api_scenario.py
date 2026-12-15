"""Основной сценарий и ошибки через HTTP API (Flask test client, соседи заменены фейками)."""
import unittest

from ticket_order import worker
from ticket_order.api import create_app
from tests.helpers import make_env


def H(account, email="", role="participant", org=None):
    h = {"X-Account-Id": account, "X-Account-Email": email, "X-Role": role}
    if org:
        h["X-Organization"] = org
    return h


BUYER = H("buyer-1", "buyer@corp.test", org="ООО Ромашка")
SUPPORT = H("support-1", role="support")


class ApiScenarioTests(unittest.TestCase):
    def setUp(self):
        self.ctx, self.clock, self.catalog, self.provider = make_env(offline_limit=5)
        self.client = create_app(self.ctx).test_client()

    def post(self, url, headers, json=None):
        return self.client.post(url, headers=headers, json=json if json is not None else {})

    def pay(self, order, **kw):
        body = {"event_id": kw.get("event_id", "ev-" + order["id"]), "provider_payment_id": order["payment"]["provider_payment_id"],
                "status": kw.get("status", "succeeded"), "amount_minor": kw.get("amount", order["total_minor"]), "currency": "RUB"}
        return self.client.post("/payments/webhook", json=body)

    def test_main_scenario_end_to_end(self):
        r = self.post("/orders", BUYER, {"edition_id": "conf", "tariff_id": "offline", "quantity": 2, "organization": "ООО Ромашка"})
        self.assertEqual(r.status_code, 201)
        order = r.json
        self.assertEqual(order["payment"]["status"], "PENDING")
        self.assertEqual(self.post(f"/orders/{order['id']}/invoice", BUYER).json["total_minor"], 1600000)

        self.assertEqual(self.pay(order).json["result"], "confirmed")
        self.assertEqual(self.pay(order).json["result"], "duplicate")
        worker.run_until_idle(self.ctx)

        tickets = self.client.get(f"/orders/{order['id']}/tickets", headers=BUYER).json
        self.assertEqual((len(tickets["tickets"]), tickets["free_seats"]), (2, 2))

        emp = H("emp-1", "emp1@corp.test")
        inv = self.post(f"/orders/{order['id']}/invitations", BUYER, {"invitee_contact": "emp1@corp.test"})
        self.assertEqual(inv.status_code, 201)
        self.assertEqual(self.client.get(f"/invitations/{inv.json['id']}", headers=emp).json["status"], "SENT")
        acc = self.post(f"/invitations/{inv.json['id']}/accept", emp)
        self.assertEqual((acc.status_code, acc.json["status"]), (200, "ASSIGNED"))
        mine = self.client.get("/me/tickets", headers=emp).json
        self.assertEqual(len(mine), 1)
        self.assertEqual(self.client.get(f"/orders/{order['id']}/tickets", headers=BUYER).json["free_seats"], 1)

        case = self.post(f"/tickets/{mine[0]['id']}/refund-requests", BUYER, {"reason": "не едет"})
        self.assertEqual(case.status_code, 201)
        dec = self.post(f"/support/refund-cases/{case.json['id']}/decision", SUPPORT, {"decision": "approve", "reason": "ок"})
        self.assertEqual(dec.json["status"], "APPROVED")
        worker.run_until_idle(self.ctx)
        self.assertEqual(self.client.get(f"/refund-cases/{case.json['id']}", headers=BUYER).json["status"], "EXECUTED")
        self.assertEqual(self.client.get(f"/tickets/{mine[0]['id']}", headers=BUYER).json["status"], "REFUNDED")
        events = self.client.get("/support/events?limit=200", headers=SUPPORT).json
        self.assertIn("RefundExecuted", {e["type"] for e in events})

    def test_errors_use_problem_json(self):
        r = self.post("/orders", BUYER, {"edition_id": "conf", "tariff_id": "offline", "quantity": 0})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.content_type, "application/problem+json")
        self.assertEqual(r.json["status"], 422)
        self.assertEqual(self.client.get("/nope").status_code, 404)
        self.assertEqual(self.client.post("/orders", headers=BUYER, data="not json", content_type="text/plain").status_code, 422)

    def test_quota_exhausted_and_dependency_outage(self):
        body = {"edition_id": "conf", "tariff_id": "offline", "quantity": 6}
        r = self.post("/orders", BUYER, body)
        self.assertEqual((r.status_code, r.json["code"]), (422, "quota_exhausted"))
        self.catalog.available = False
        self.assertEqual(self.post("/orders", BUYER, {**body, "quantity": 1}).status_code, 503)
        self.catalog.available = True
        self.provider.available = False
        o = self.post("/orders", BUYER, {**body, "quantity": 1})
        self.assertEqual((o.status_code, o.json["payment"]["status"]), (201, "NEW"))  # заказ сохранён
        self.assertEqual(self.post(f"/orders/{o.json['id']}/payment", BUYER).status_code, 503)
        self.provider.available = True
        self.assertEqual(self.post(f"/orders/{o.json['id']}/payment", BUYER).json["payment"]["status"], "PENDING")

    def test_authentication_and_authorization(self):
        self.assertEqual(self.client.get("/orders").status_code, 401)
        order = self.post("/orders", BUYER, {"edition_id": "conf", "tariff_id": "online", "quantity": 1}).json
        stranger = H("stranger", "s@x.test")
        self.assertEqual(self.client.get(f"/orders/{order['id']}", headers=stranger).status_code, 404)
        self.assertEqual(self.client.get(f"/orders/{order['id']}/tickets", headers=stranger).status_code, 404)
        self.assertEqual(self.post(f"/orders/{order['id']}/cancel", stranger).status_code, 404)
        self.assertEqual(self.client.get("/support/payments", headers=BUYER).status_code, 403)
        self.assertEqual(self.client.get("/support/events", headers=stranger).status_code, 403)
        self.assertEqual(self.client.get("/orders", headers=stranger).json, [])

    def test_idempotency_key_on_order_creation(self):
        body = {"edition_id": "conf", "tariff_id": "offline", "quantity": 2}
        h = {**BUYER, "Idempotency-Key": "k-1"}
        a, b = self.post("/orders", h, body), self.post("/orders", h, body)
        self.assertEqual((a.status_code, b.status_code, b.headers.get("Idempotent-Replay")), (201, 201, "true"))
        self.assertEqual(a.json["id"], b.json["id"])
        self.assertEqual(self.post("/orders", h, {**body, "quantity": 3}).status_code, 422)
        self.assertEqual(len(self.client.get("/orders", headers=BUYER).json), 1)  # резерв не задвоился

    def test_ticket_used_event_from_access(self):
        order = self.post("/orders", BUYER, {"edition_id": "conf", "tariff_id": "online", "quantity": 1}).json
        self.pay(order)
        worker.run_until_idle(self.ctx)
        emp = H("emp-1", "emp1@corp.test")
        inv = self.post(f"/orders/{order['id']}/invitations", BUYER, {"invitee_contact": "emp1@corp.test"}).json
        tid = self.post(f"/invitations/{inv['id']}/accept", emp).json["id"]
        ev = {"event_id": "acc-1", "type": "TicketUsed", "payload": {"ticket_id": tid}}
        self.assertEqual(self.post("/internal/events", {"X-Service-Token": "internal-test-token"}, ev).status_code, 202)
        self.assertEqual(self.post("/internal/events", {"X-Service-Token": "wrong"}, ev).status_code, 403)
        self.assertEqual(self.client.get(f"/tickets/{tid}", headers=emp).json["status"], "USED")
        r = self.post(f"/tickets/{tid}/replace", BUYER, {"invitee_contact": "new@corp.test"})
        self.assertEqual((r.status_code, r.json["code"]), (409, "ticket_used"))

    def test_support_review_flow_over_http(self):
        order = self.post("/orders", BUYER, {"edition_id": "conf", "tariff_id": "offline", "quantity": 1}).json
        self.assertEqual(self.pay(order, amount=1).json["result"], "under_review")
        items = self.client.get("/support/payments?status=UNDER_REVIEW", headers=SUPPORT).json
        self.assertEqual(len(items), 1)
        r = self.post(f"/support/payments/{items[0]['id']}/resolve", SUPPORT, {"decision": "refund", "reason": "сумма не совпала"})
        self.assertEqual(r.json["status"], "REFUND_PENDING")
        worker.run_until_idle(self.ctx)
        self.assertEqual(self.client.get(f"/orders/{order['id']}", headers=BUYER).json["payment"]["status"], "REFUNDED")


if __name__ == "__main__":
    unittest.main()
