"""Устойчивость: кэш, перегрузка, переполнение очереди событий, бронь, сага."""
import threading
import time
import unittest

from ticket_order import orders, ticketing, worker
from ticket_order.api import create_app
from ticket_order.clients import CachedCatalog
from ticket_order.errors import CatalogUnavailable
from ticket_order.outbox import emit, outbox_stats, requeue_event
from tests.helpers import BUYER, SUPPORT, make_env, paid_order, webhook


def H(account, role="participant", org=None, email=""):
    h = {"X-Account-Id": account, "X-Role": role, "X-Account-Email": email}
    if org:
        h["X-Organization"] = org
    return h


class CacheTests(unittest.TestCase):
    class Inner:
        def __init__(self):
            self.calls, self.down, self.delay = 0, False, 0.0

        def get_tariff(self, e, t):
            self.calls += 1
            time.sleep(self.delay)
            if self.down:
                raise CatalogUnavailable("down")
            return {"price_minor": 100 * self.calls}

    def setUp(self):
        self.now = [0.0]
        self.inner = self.Inner()
        self.cache = CachedCatalog(self.inner, ttl=30, stale_ttl=300, clock=lambda: self.now[0])

    def test_hit_then_expire(self):
        a = self.cache.get_tariff("e", "t")
        b = self.cache.get_tariff("e", "t")
        self.assertEqual((a, b, self.inner.calls, self.cache.hits, self.cache.misses), (a, a, 1, 1, 1))
        self.now[0] = 31
        self.assertNotEqual(self.cache.get_tariff("e", "t"), a)
        self.assertEqual(self.inner.calls, 2)

    def test_stale_value_is_served_while_catalog_is_down(self):
        a = self.cache.get_tariff("e", "t")
        self.inner.down = True
        self.now[0] = 60  # TTL истёк, но данные ещё не слишком старые
        self.assertEqual(self.cache.get_tariff("e", "t"), a)
        self.assertEqual(self.cache.stale_served, 1)
        self.now[0] = 1000  # слишком старые данные не отдаём
        with self.assertRaises(CatalogUnavailable):
            self.cache.get_tariff("e", "t")

    def test_stampede_protection_makes_one_upstream_call(self):
        self.inner.delay = 0.2
        results = []
        ts = [threading.Thread(target=lambda: results.append(self.cache.get_tariff("e", "t"))) for _ in range(30)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual((self.inner.calls, len(results), len({r["price_minor"] for r in results})), (1, 30, 1))


class OverloadTests(unittest.TestCase):
    def test_queue_overflow_returns_503_with_retry_after_and_service_recovers(self):
        ctx, clock, catalog, provider = make_env(max_inflight=1, inflight_wait_seconds=0.2)
        client = create_app(ctx).test_client()
        slow = catalog.get_tariff

        def slow_tariff(e, t):
            time.sleep(0.8)
            return slow(e, t)
        catalog.get_tariff = slow_tariff
        results = []

        def go():
            results.append(client.post("/orders", headers=H("u"), json={"edition_id": "conf", "tariff_id": "online", "quantity": 1}))
        ts = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        codes = sorted(r.status_code for r in results)
        self.assertEqual(codes[0], 201)
        self.assertIn(503, codes)  # очередь переполнена: часть запросов отклонена, а не повесила сервис
        rejected = next(r for r in results if r.status_code == 503)
        self.assertEqual(rejected.headers["Retry-After"], "1")
        self.assertEqual(rejected.content_type, "application/problem+json")
        catalog.get_tariff = slow
        self.assertEqual(client.post("/orders", headers=H("u"), json={"edition_id": "conf", "tariff_id": "online", "quantity": 1}).status_code, 201)
        self.assertEqual(client.get("/health").status_code, 200)  # проверка здоровья не стоит в очереди

    def test_event_backlog_stops_new_orders_instead_of_growing_forever(self):
        ctx, clock, catalog, provider = make_env(outbox_backlog_limit=5)
        client = create_app(ctx).test_client()
        body = {"edition_id": "conf", "tariff_id": "online", "quantity": 1}
        with ctx.db.tx() as c:
            for _ in range(6):
                emit(c, clock(), "Noise", {})
        ctx._backlog = (0.0, 0)
        r = client.post("/orders", headers=H("u"), json=body)
        self.assertEqual((r.status_code, r.headers["Retry-After"]), (503, "5"))
        worker.run_until_idle(ctx)  # воркер разобрал хвост
        ctx._backlog = (0.0, 0)
        self.assertEqual(client.post("/orders", headers=H("u"), json=body).status_code, 201)

    def test_poison_event_becomes_dead_and_can_be_requeued(self):
        ctx, clock, *_ = make_env(outbox_max_attempts=3)
        client = create_app(ctx).test_client()
        state = {"fail": True}

        def poison(c, env):
            if state["fail"]:
                raise RuntimeError("cannot handle")
        ctx.bus.buses[0].subscribe("Poison", poison)
        with ctx.db.tx() as c:
            emit(c, clock(), "Poison", {})
            emit(c, clock(), "Fine", {})
        for _ in range(3):
            worker.run_once(ctx)
        self.assertEqual(outbox_stats(ctx), {"pending": 0, "dead": 1})  # «мёртвое» событие не блокирует остальные
        self.assertEqual(client.get("/health/ready").json["status"], "degraded")
        state["fail"] = False
        with ctx.db.read() as c:
            row = c.execute("SELECT id FROM outbox WHERE type='Poison'").fetchone()[0]
        self.assertEqual(client.post(f"/support/events/{row}/requeue", headers=H("s", "support")).status_code, 200)
        worker.run_until_idle(ctx)
        self.assertEqual(outbox_stats(ctx), {"pending": 0, "dead": 0})

    def test_large_event_backlog_is_drained_in_batches(self):
        ctx, clock, *_ = make_env(outbox_batch_size=100)
        with ctx.db.tx() as c:
            for _ in range(1050):
                emit(c, clock(), "Noise", {})
        stats = worker.run_once(ctx)
        self.assertEqual(stats["events"], 1050)
        self.assertEqual(outbox_stats(ctx)["pending"], 0)


class ReservationTests(unittest.TestCase):
    def setUp(self):
        self.ctx, self.clock, self.catalog, self.provider = make_env(offline_limit=5)

    def reservation(self, oid):
        return orders.get_order(self.ctx, oid, BUYER)["reservation"]

    def test_reservation_lifecycle(self):
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        self.assertEqual(o["reservation"]["status"], "ACTIVE")
        self.assertEqual((o["reservation"]["quantity"], o["reservation"]["expires_at"]), (2, o["pay_before"]))
        orders.handle_webhook(self.ctx, webhook(o["payment"]["provider_payment_id"], amount=o["total_minor"]))
        self.assertEqual(self.reservation(o["id"])["status"], "CONVERTED")
        expired = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        self.clock.advance(self.ctx.settings.reservation_ttl_seconds + 1)
        worker.run_once(self.ctx)
        self.assertEqual(self.reservation(expired["id"])["status"], "RELEASED")
        cancelled = orders.place_order(self.ctx, BUYER, "conf", "offline", 1)
        orders.cancel_order(self.ctx, cancelled["id"], BUYER)
        self.assertEqual(self.reservation(cancelled["id"])["status"], "RELEASED")

    def test_reservations_never_exceed_quota_in_total(self):
        placed = 0
        for _ in range(8):
            try:
                orders.place_order(self.ctx, BUYER, "conf", "offline", 1)
                placed += 1
            except Exception:
                pass
        self.assertEqual(placed, 5)
        with self.ctx.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM orders_reservations WHERE status='ACTIVE'").fetchone()[0], 5)


class SagaTimelineTests(unittest.TestCase):
    def test_timeline_shows_steps_and_current_state_to_support_only(self):
        ctx, clock, catalog, provider = make_env()
        client = create_app(ctx).test_client()
        o = paid_order(ctx, 2)
        inv = ticketing.invite(ctx, o["id"], BUYER, "emp1@corp.test")
        from tests.helpers import employee
        t = ticketing.accept_invitation(ctx, inv["id"], employee(1))
        case = ticketing.request_refund(ctx, t["id"], BUYER, "r")
        ticketing.decide_refund(ctx, case["id"], SUPPORT, "approve", "ok")
        worker.run_until_idle(ctx)
        r = client.get(f"/support/orders/{o['id']}/timeline", headers=H("s", "support"))
        self.assertEqual(r.status_code, 200)
        steps = [s["event"] for s in r.json["steps"]]
        self.assertEqual(steps[:3], ["OrderPlaced", "ReservationCreated", "PaymentConfirmed"])
        for e in ("TicketsIssued", "TicketAssigned", "RefundApproved", "RefundExecuted"):
            self.assertIn(e, steps)
        st = r.json["state"]
        self.assertEqual((st["order"], st["reservation"], st["payment"]["status"]), ("PAID", "CONVERTED", "CONFIRMED"))
        self.assertEqual((st["tickets"], st["refunds"]), ({"ISSUED": 1, "REFUNDED": 1}, {"EXECUTED": 1}))
        self.assertEqual(client.get(f"/support/orders/{o['id']}/timeline", headers=H("u")).status_code, 403)


if __name__ == "__main__":
    unittest.main()
