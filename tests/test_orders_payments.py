import unittest

from ticket_order import orders, ticketing, worker
from ticket_order.errors import Conflict, NotFound, ServiceUnavailable, Unprocessable
from tests.helpers import BUYER, OUTSIDER, SUPPORT, make_env, paid_order, webhook


class OrdersTests(unittest.TestCase):
    def setUp(self):
        self.ctx, self.clock, self.catalog, self.provider = make_env(offline_limit=5)

    def tickets(self, order_id):
        return ticketing.list_order_tickets(self.ctx, order_id, BUYER)["tickets"]

    def test_order_fixes_price_and_shows_deadline(self):  # R05, R06, R07
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 3, "ООО Ромашка")
        self.assertEqual((o["status"], o["unit_price_minor"], o["total_minor"]), ("AWAITING_PAYMENT", 800000, 2400000))
        self.assertTrue(o["pay_before"] > o["created_at"])
        self.assertEqual(o["payment"]["status"], "PENDING")
        self.catalog.tariffs[("conf", "offline")]["price_minor"] = 999999  # тариф изменился позже
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["total_minor"], 2400000)

    def test_quota_is_never_exceeded(self):  # R07
        orders.place_order(self.ctx, BUYER, "conf", "offline", 4)
        with self.assertRaises(Unprocessable) as cm:
            orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        self.assertEqual(cm.exception.extra["code"], "quota_exhausted")
        orders.place_order(self.ctx, BUYER, "conf", "offline", 1)  # последнее место ещё можно
        with self.assertRaises(Unprocessable):
            orders.place_order(self.ctx, BUYER, "conf", "offline", 1)

    def test_online_tickets_have_no_quota(self):
        o = orders.place_order(self.ctx, BUYER, "conf", "online", 50)
        self.assertEqual(o["status"], "AWAITING_PAYMENT")

    def test_invalid_quantity(self):
        for q in (0, -1, "2", None, 10_000):
            with self.assertRaises(Unprocessable):
                orders.place_order(self.ctx, BUYER, "conf", "offline", q)

    def test_unpaid_order_expires_and_releases_reservation(self):  # R07
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 5)
        with self.assertRaises(Unprocessable):
            orders.place_order(self.ctx, BUYER, "conf", "offline", 1)
        self.clock.advance(self.ctx.settings.reservation_ttl_seconds + 1)
        self.assertEqual(worker.run_once(self.ctx)["expired_orders"], 1)
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["status"], "EXPIRED")
        orders.place_order(self.ctx, BUYER, "conf", "offline", 5)  # места вернулись

    def test_cancel_releases_reservation(self):
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 5)
        orders.cancel_order(self.ctx, o["id"], BUYER)
        orders.place_order(self.ctx, BUYER, "conf", "offline", 5)

    def test_paid_order_cannot_be_cancelled(self):
        o = paid_order(self.ctx, 1)
        with self.assertRaises(Conflict):
            orders.cancel_order(self.ctx, o["id"], BUYER)

    def test_payment_issues_exactly_n_tickets(self):  # R08
        o = paid_order(self.ctx, 3)
        self.assertEqual(o["status"], "PAID")
        self.assertEqual(len(self.tickets(o["id"])), 3)

    def test_duplicate_then_stale_pending_webhook(self):  # приёмка: повтор и старое «ожидание»
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        pid, total = o["payment"]["provider_payment_id"], o["total_minor"]
        ok = webhook(pid, amount=total)
        self.assertEqual(orders.handle_webhook(self.ctx, ok)["result"], "confirmed")
        self.assertEqual(orders.handle_webhook(self.ctx, ok)["result"], "duplicate")
        self.assertEqual(orders.handle_webhook(self.ctx, webhook(pid, amount=total))["result"], "ignored")  # другое id, тот же итог
        self.assertEqual(orders.handle_webhook(self.ctx, webhook(pid, "pending", total))["result"], "ignored")
        self.assertEqual(orders.handle_webhook(self.ctx, webhook(pid, "failed", total))["result"], "ignored")
        worker.run_until_idle(self.ctx)
        self.assertEqual(len(self.tickets(o["id"])), 2)
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["payment"]["status"], "CONFIRMED")

    def test_duplicate_payment_confirmed_event_does_not_duplicate_tickets(self):  # at-least-once
        o = paid_order(self.ctx, 2)
        from ticket_order.outbox import emit
        with self.ctx.db.tx() as c:  # то же событие оплаты, но с новым event_id
            emit(c, self.ctx.now(), "PaymentConfirmed", orders._confirm_event(
                {"id": o["id"], "buyer_account_id": "buyer-1", "organization": None, "edition_id": "conf", "tariff_id": "offline",
                 "kind": "offline", "quantity": 2, "unit_price_minor": 800000, "currency": "RUB"}, "p", False))
        worker.run_until_idle(self.ctx)
        self.assertEqual(len(self.tickets(o["id"])), 2)

    def test_amount_mismatch_goes_to_review_without_tickets(self):  # R08
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        r = orders.handle_webhook(self.ctx, webhook(o["payment"]["provider_payment_id"], amount=o["total_minor"] - 1))
        self.assertEqual(r["result"], "under_review")
        worker.run_until_idle(self.ctx)
        self.assertEqual(self.tickets(o["id"]), [])
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["payment"]["status"], "UNDER_REVIEW")

    def test_payment_after_reservation_released_goes_to_review_and_support_resolves(self):  # R08, R30
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        pid = o["payment"]["provider_payment_id"]
        self.clock.advance(self.ctx.settings.reservation_ttl_seconds + 1)
        worker.run_once(self.ctx)
        self.assertEqual(orders.handle_webhook(self.ctx, webhook(pid, amount=o["total_minor"]))["result"], "under_review")
        pay = orders.list_payments(self.ctx, SUPPORT, "UNDER_REVIEW")[0]
        self.assertEqual(pay["review_reason"], "reservation_released")
        with self.assertRaises(Unprocessable):
            orders.resolve_payment(self.ctx, pay["id"], SUPPORT, "issue_tickets", "")
        orders.resolve_payment(self.ctx, pay["id"], SUPPORT, "issue_tickets", "места ещё свободны")
        worker.run_until_idle(self.ctx)
        self.assertEqual(len(self.tickets(o["id"])), 2)
        with self.ctx.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM audit_log WHERE action LIKE 'resolve_payment%'").fetchone()[0], 1)

    def test_resolve_by_refund_returns_money(self):
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        orders.handle_webhook(self.ctx, webhook(o["payment"]["provider_payment_id"], amount=1))
        pay = orders.list_payments(self.ctx, SUPPORT, "UNDER_REVIEW")[0]
        orders.resolve_payment(self.ctx, pay["id"], SUPPORT, "refund", "сумма не совпала")
        worker.run_until_idle(self.ctx)
        self.assertEqual(len(self.provider.refunds), 1)
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["payment"]["status"], "REFUNDED")

    def test_only_support_can_resolve(self):
        with self.assertRaises(Exception):
            orders.resolve_payment(self.ctx, "x", BUYER, "refund", "r")

    def test_provider_down_keeps_order_and_payment_can_be_retried(self):  # качество: сбой провайдера
        self.provider.available = False
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        self.assertEqual(o["status"], "AWAITING_PAYMENT")
        self.assertEqual(o["payment"]["status"], "NEW")
        with self.assertRaises(ServiceUnavailable):
            orders.ensure_payment_session(self.ctx, o["id"], BUYER)
        self.provider.available = True
        orders.ensure_payment_session(self.ctx, o["id"], BUYER)
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["payment"]["status"], "PENDING")
        orders.ensure_payment_session(self.ctx, o["id"], BUYER)  # повтор не создаёт второй платёж
        self.assertEqual(len(self.provider.payments), 1)

    def test_catalog_down_is_reported(self):
        self.catalog.available = False
        with self.assertRaises(ServiceUnavailable):
            orders.place_order(self.ctx, BUYER, "conf", "offline", 1)

    def test_failed_payment_allows_new_attempt(self):
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 1)
        orders.handle_webhook(self.ctx, webhook(o["payment"]["provider_payment_id"], "failed", o["total_minor"]))
        orders.ensure_payment_session(self.ctx, o["id"], BUYER)
        self.assertEqual(len(self.provider.payments), 2)

    def test_other_users_cannot_see_order(self):  # условия качества: права
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 1, "ООО Ромашка")
        with self.assertRaises(NotFound):
            orders.get_order(self.ctx, o["id"], OUTSIDER)
        from ticket_order.auth import Actor
        colleague = Actor("colleague", "", "participant", "ООО Ромашка")
        self.assertEqual(orders.get_order(self.ctx, o["id"], colleague)["id"], o["id"])  # своя организация

    def test_invoice_only_for_organizations(self):  # R06
        corp = orders.place_order(self.ctx, BUYER, "conf", "online", 2, "ООО Ромашка")
        inv = orders.invoice(self.ctx, corp["id"], BUYER)
        self.assertEqual(inv["total_minor"], 600000)
        self.assertEqual(orders.invoice(self.ctx, corp["id"], BUYER)["number"], inv["number"])
        private = orders.place_order(self.ctx, BUYER, "conf", "online", 1)
        with self.assertRaises(Unprocessable):
            orders.invoice(self.ctx, private["id"], BUYER)


if __name__ == "__main__":
    unittest.main()
