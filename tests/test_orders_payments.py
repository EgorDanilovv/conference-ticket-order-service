import unittest

from ticket_order import orders, ticketing, worker
from ticket_order.errors import Conflict, Forbidden, NotFound, ServiceUnavailable, Unprocessable
from tests.helpers import BUYER, OUTSIDER, SUPPORT, make_env, paid_order, run_parallel, webhook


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

    def test_concurrent_orders_never_exceed_quota(self):  # R07: атомарный резерв при гонке
        res = run_parallel([lambda: orders.place_order(self.ctx, BUYER, "conf", "offline", 1) for _ in range(8)])
        self.assertEqual(sum(1 for r in res if r[0] == "ok"), 5)  # лимит 5: ровно 5 успехов, не больше
        for kind, exc in res:
            if kind == "err":
                self.assertIsInstance(exc, Unprocessable)
                self.assertEqual(exc.extra["code"], "quota_exhausted")
        self.assertEqual(len(orders.list_orders(self.ctx, BUYER)), 5)  # неудачные попытки заказов не оставили

    def test_concurrent_orders_with_larger_quantity_never_exceed_quota(self):  # R07
        res = run_parallel([lambda: orders.place_order(self.ctx, BUYER, "conf", "offline", 2) for _ in range(4)])
        self.assertEqual(sum(1 for r in res if r[0] == "ok"), 2)  # 2 заказа по 2 места = 4 из 5, третий уже не влезает
        reserved = sum(o["quantity"] for o in orders.list_orders(self.ctx, BUYER))
        self.assertLessEqual(reserved, 5)
        orders.place_order(self.ctx, BUYER, "conf", "offline", 1)  # оставшееся одно место по-прежнему доступно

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

    def test_currency_mismatch_goes_to_review_without_tickets(self):  # R08
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        r = orders.handle_webhook(self.ctx, webhook(o["payment"]["provider_payment_id"], amount=o["total_minor"], currency="USD"))
        self.assertEqual(r["result"], "under_review")
        worker.run_until_idle(self.ctx)
        self.assertEqual(self.tickets(o["id"]), [])
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["payment"]["status"], "UNDER_REVIEW")

    def test_succeeded_webhook_without_amount_goes_to_review(self):  # R08: сумма не подтверждена
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 1)
        r = orders.handle_webhook(self.ctx, webhook(o["payment"]["provider_payment_id"], amount=None))
        self.assertEqual(r["result"], "under_review")
        self.assertEqual(self.tickets(o["id"]), [])

    def test_webhook_for_unknown_payment_is_recorded_and_ignored(self):
        r = orders.handle_webhook(self.ctx, webhook("pay_does_not_exist", amount=1))
        self.assertEqual(r["result"], "unknown_payment")
        worker.run_until_idle(self.ctx)
        self.assertEqual(orders.list_payments(self.ctx, SUPPORT), [])

    def test_malformed_webhook_is_rejected(self):
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 1)
        pid = o["payment"]["provider_payment_id"]
        for bad in ({}, {"event_id": "e1", "status": "succeeded"},  # нет provider_payment_id
                    {"provider_payment_id": pid, "status": "succeeded"},  # нет event_id
                    {"event_id": "e2", "provider_payment_id": pid},  # нет статуса
                    webhook(pid, status="refunded", amount=o["total_minor"])):  # неизвестный статус
            with self.assertRaises(Unprocessable):
                orders.handle_webhook(self.ctx, bad)
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["payment"]["status"], "PENDING")  # платёж не тронут

    def test_payment_for_cancelled_order_goes_to_review_without_tickets(self):  # R08
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        orders.cancel_order(self.ctx, o["id"], BUYER)
        r = orders.handle_webhook(self.ctx, webhook(o["payment"]["provider_payment_id"], amount=o["total_minor"]))
        self.assertEqual(r["result"], "under_review")
        worker.run_until_idle(self.ctx)
        self.assertEqual(self.tickets(o["id"]), [])
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["status"], "CANCELLED")  # заказ не «воскрес»
        pay = orders.list_payments(self.ctx, SUPPORT, "UNDER_REVIEW")[0]
        self.assertTrue(pay["review_reason"].startswith("order_"))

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

    def under_review_payment(self):
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        orders.handle_webhook(self.ctx, webhook(o["payment"]["provider_payment_id"], amount=1))  # сумма не совпала
        return o, orders.list_payments(self.ctx, SUPPORT, "UNDER_REVIEW")[0]

    def test_only_support_can_resolve(self):  # R30
        o, pay = self.under_review_payment()  # настоящий платёж на разборе, а не несуществующий id
        for actor in (BUYER, OUTSIDER):
            with self.assertRaises(Forbidden):
                orders.resolve_payment(self.ctx, pay["id"], actor, "refund", "хочу вернуть")
            with self.assertRaises(Forbidden):
                orders.list_payments(self.ctx, actor)
        self.assertEqual(orders.get_order(self.ctx, o["id"], BUYER)["payment"]["status"], "UNDER_REVIEW")  # ничего не изменилось
        worker.run_until_idle(self.ctx)
        self.assertEqual(len(self.provider.refunds), 0)  # деньги не возвращались
        with self.ctx.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM audit_log WHERE action LIKE 'resolve_payment%'").fetchone()[0], 0)

    def test_payment_cannot_be_resolved_twice(self):  # R30
        o, pay = self.under_review_payment()
        orders.resolve_payment(self.ctx, pay["id"], SUPPORT, "refund", "сумма не совпала")
        with self.assertRaises(Conflict):
            orders.resolve_payment(self.ctx, pay["id"], SUPPORT, "refund", "ещё раз")
        with self.assertRaises(Conflict):
            orders.resolve_payment(self.ctx, pay["id"], SUPPORT, "issue_tickets", "передумали")
        worker.run_until_idle(self.ctx)
        self.assertEqual(len(self.provider.refunds), 1)  # возврат один
        self.assertEqual(self.tickets(o["id"]), [])

    def test_resolve_requires_valid_decision_and_unknown_payment(self):
        _, pay = self.under_review_payment()
        with self.assertRaises(Unprocessable):
            orders.resolve_payment(self.ctx, pay["id"], SUPPORT, "keep_money", "r")
        with self.assertRaises(NotFound):
            orders.resolve_payment(self.ctx, "no-such-payment", SUPPORT, "refund", "r")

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
