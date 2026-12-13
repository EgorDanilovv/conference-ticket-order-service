import threading
import unittest

from ticket_order import orders, ticketing, worker
from ticket_order.errors import Conflict, Forbidden, Gone, NotFound
from tests.helpers import BUYER, OUTSIDER, SUPPORT, employee, make_env, paid_order, webhook


def run_parallel(fns):
    results, lock = [], threading.Lock()
    barrier = threading.Barrier(len(fns))

    def go(fn):
        barrier.wait()
        try:
            r = ("ok", fn())
        except Exception as exc:
            r = ("err", exc)
        with lock:
            results.append(r)
    ts = [threading.Thread(target=go, args=(f,)) for f in fns]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return results


class TicketingTests(unittest.TestCase):
    def setUp(self):
        self.ctx, self.clock, self.catalog, self.provider = make_env(offline_limit=10)
        self.order = paid_order(self.ctx, 3)
        self.oid = self.order["id"]

    def invite_and_accept(self, n):
        inv = ticketing.invite(self.ctx, self.oid, BUYER, employee(n).email)
        return ticketing.accept_invitation(self.ctx, inv["id"], employee(n))

    def free(self):
        return ticketing.list_order_tickets(self.ctx, self.oid, BUYER)["free_seats"]

    def test_invitation_and_acceptance_gives_personal_ticket(self):  # R09
        t = self.invite_and_accept(1)
        self.assertEqual((t["status"], t["owner_account_id"]), ("ASSIGNED", "emp-1"))
        self.assertEqual(self.free(), 2)
        self.assertEqual([x["id"] for x in ticketing.list_my_tickets(self.ctx, employee(1))], [t["id"]])

    def test_buyer_has_no_personal_access_for_unassigned_ticket(self):  # R09
        self.assertEqual(ticketing.list_my_tickets(self.ctx, BUYER), [])

    def test_cannot_invite_before_tickets_are_issued(self):
        o = orders.place_order(self.ctx, BUYER, "conf", "online", 1, "ООО Ромашка")
        with self.assertRaises(Conflict):
            ticketing.invite(self.ctx, o["id"], BUYER, "a@b.test")

    def test_only_buyer_can_invite(self):
        with self.assertRaises(NotFound):
            ticketing.invite(self.ctx, self.oid, OUTSIDER, "a@b.test")

    def test_only_invited_contact_can_accept(self):
        inv = ticketing.invite(self.ctx, self.oid, BUYER, employee(1).email)
        with self.assertRaises(Forbidden):
            ticketing.accept_invitation(self.ctx, inv["id"], employee(2))

    def test_double_accept_by_same_person_is_rejected(self):
        inv = ticketing.invite(self.ctx, self.oid, BUYER, employee(1).email)
        ticketing.accept_invitation(self.ctx, inv["id"], employee(1))
        with self.assertRaises(Conflict):
            ticketing.accept_invitation(self.ctx, inv["id"], employee(1))
        self.assertEqual(self.free(), 2)

    def test_revoked_invitation_cannot_be_accepted(self):  # R10
        inv = ticketing.invite(self.ctx, self.oid, BUYER, employee(1).email)
        ticketing.revoke_invitation(self.ctx, inv["id"], BUYER)
        with self.assertRaises(Conflict):
            ticketing.accept_invitation(self.ctx, inv["id"], employee(1))
        self.assertEqual(self.free(), 3)

    def test_expired_invitation_is_gone(self):
        inv = ticketing.invite(self.ctx, self.oid, BUYER, employee(1).email)
        self.clock.advance(self.ctx.settings.invitation_ttl_seconds + 1)
        with self.assertRaises(Gone):
            ticketing.accept_invitation(self.ctx, inv["id"], employee(1))
        self.assertEqual(worker.run_once(self.ctx)["expired_invitations"], 1)
        self.assertEqual(ticketing.get_invitation(self.ctx, inv["id"], BUYER)["status"], "EXPIRED")

    def test_two_people_accept_last_seat_concurrently(self):  # приёмка: гонка за последнее место
        self.invite_and_accept(1)
        self.invite_and_accept(2)
        invs = [ticketing.invite(self.ctx, self.oid, BUYER, employee(n).email) for n in (3, 4)]
        res = run_parallel([lambda i=i, n=n: ticketing.accept_invitation(self.ctx, i["id"], employee(n)) for i, n in zip(invs, (3, 4))])
        self.assertEqual(sorted(r[0] for r in res), ["err", "ok"])
        loser = next(r[1] for r in res if r[0] == "err")
        self.assertIsInstance(loser, Conflict)
        self.assertEqual(loser.extra["code"], "no_free_seat")
        tickets = ticketing.list_order_tickets(self.ctx, self.oid, BUYER)["tickets"]
        self.assertEqual(sum(1 for t in tickets if t["owner_account_id"]), 3)  # назначено не больше купленного
        self.assertEqual(len({t["owner_account_id"] for t in tickets if t["owner_account_id"]}), 3)

    def test_many_concurrent_accepts_never_oversell(self):
        invs = [(n, ticketing.invite(self.ctx, self.oid, BUYER, employee(n).email)) for n in range(1, 9)]
        res = run_parallel([lambda i=i, n=n: ticketing.accept_invitation(self.ctx, i["id"], employee(n)) for n, i in invs])
        self.assertEqual(sum(1 for r in res if r[0] == "ok"), 3)
        self.assertEqual(self.free(), 0)

    def test_concurrent_duplicate_webhooks_issue_exactly_n_tickets(self):  # R08
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 4)
        msg = webhook(o["payment"]["provider_payment_id"], amount=o["total_minor"], event_id="same-event")
        res = run_parallel([lambda: orders.handle_webhook(self.ctx, msg) for _ in range(8)])
        self.assertEqual(sorted(r[1]["result"] for r in res).count("confirmed"), 1)
        worker.run_until_idle(self.ctx)
        self.assertEqual(len(ticketing.list_order_tickets(self.ctx, o["id"], BUYER)["tickets"]), 4)

    def test_payment_racing_with_expiry_is_consistent(self):  # R07, R08
        o = orders.place_order(self.ctx, BUYER, "conf", "offline", 2)
        self.clock.advance(self.ctx.settings.reservation_ttl_seconds + 1)
        msg = webhook(o["payment"]["provider_payment_id"], amount=o["total_minor"])
        res = run_parallel([lambda: orders.handle_webhook(self.ctx, msg), lambda: orders.expire_reservations(self.ctx)])
        self.assertTrue(all(r[0] == "ok" for r in res))
        worker.run_until_idle(self.ctx)
        order = orders.get_order(self.ctx, o["id"], BUYER)
        n = len(ticketing.list_order_tickets(self.ctx, o["id"], BUYER)["tickets"])
        if order["status"] == "PAID":
            self.assertEqual((n, order["payment"]["status"]), (2, "CONFIRMED"))
        else:  # резерв освободился первым: оплата ушла на разбор, билетов нет
            self.assertEqual((order["status"], n, order["payment"]["status"]), ("EXPIRED", 0, "UNDER_REVIEW"))

    # ----- замена участника -----
    def test_replace_participant_before_use(self):  # R10
        t = self.invite_and_accept(1)
        inv = ticketing.replace_participant(self.ctx, t["id"], BUYER, employee(2).email)
        self.assertEqual(ticketing.get_ticket(self.ctx, t["id"], BUYER)["owner_account_id"], None)
        self.assertEqual(ticketing.list_my_tickets(self.ctx, employee(1)), [])  # прежний владелец потерял доступ
        # место закреплено за новым приглашением: чужой общий приём его не займёт
        other = ticketing.invite(self.ctx, self.oid, BUYER, employee(3).email)
        ticketing.accept_invitation(self.ctx, other["id"], employee(3))
        ticketing.accept_invitation(self.ctx, inv["id"], employee(2))
        self.assertEqual(ticketing.get_ticket(self.ctx, t["id"], BUYER)["owner_account_id"], "emp-2")
        hist = ticketing.ticket_history(self.ctx, t["id"], SUPPORT)
        self.assertIn("assignment_revoked", [h["action"] for h in hist])  # история замены сохранена

    def test_replace_after_use_goes_through_support(self):  # R10
        t = self.invite_and_accept(1)
        self.ctx.bus.publish(self.ctx, {"event_id": "u1", "type": "TicketUsed", "payload": {"ticket_id": t["id"]}})
        self.assertEqual(ticketing.get_ticket(self.ctx, t["id"], BUYER)["status"], "USED")
        with self.assertRaises(Conflict) as cm:
            ticketing.replace_participant(self.ctx, t["id"], BUYER, employee(2).email)
        self.assertEqual(cm.exception.extra["code"], "ticket_used")
        out = ticketing.support_replace(self.ctx, t["id"], SUPPORT, "emp-9", "сотрудник заболел")
        self.assertEqual(out["owner_account_id"], "emp-9")
        with self.ctx.db.read() as c:
            row = c.execute("SELECT old_value,new_value,reason FROM audit_log WHERE action='support_replace'").fetchone()
        self.assertEqual(tuple(row), ("emp-1", "emp-9", "сотрудник заболел"))  # автор, прежнее значение, причина

    def test_ticket_used_event_is_idempotent(self):
        t = self.invite_and_accept(1)
        ev = {"event_id": "u1", "type": "TicketUsed", "payload": {"ticket_id": t["id"]}}
        self.ctx.bus.publish(self.ctx, ev)
        self.ctx.bus.publish(self.ctx, ev)
        self.assertEqual(ticketing.get_ticket(self.ctx, t["id"], BUYER)["version"], t["version"] + 1)

    # ----- возврат -----
    def test_refund_one_ticket_keeps_the_others_working(self):  # R11
        t1, t2 = self.invite_and_accept(1), self.invite_and_accept(2)
        case = ticketing.request_refund(self.ctx, t1["id"], BUYER, "сотрудник уволился")
        self.assertEqual(case["status"], "REQUESTED")
        with self.assertRaises(Conflict):  # второй запрос по тому же билету
            ticketing.request_refund(self.ctx, t1["id"], BUYER, "ещё раз")
        ticketing.decide_refund(self.ctx, case["id"], SUPPORT, "approve", "ок")
        worker.run_until_idle(self.ctx)
        self.assertEqual(ticketing.get_ticket(self.ctx, t1["id"], BUYER)["status"], "REFUNDED")
        self.assertEqual(ticketing.get_ticket(self.ctx, t2["id"], employee(2))["status"], "ASSIGNED")
        self.assertEqual(ticketing.get_refund_case(self.ctx, case["id"], BUYER)["status"], "EXECUTED")
        self.assertEqual(list(self.provider.refunds.values())[0]["amount"], 800000)  # сумма одного билета
        self.assertEqual(orders.get_order(self.ctx, self.oid, BUYER)["payment"]["status"], "CONFIRMED")
        self.assertEqual(self.free(), 1)

    def test_refund_survives_provider_outage(self):  # R11, качество
        t = self.invite_and_accept(1)
        case = ticketing.request_refund(self.ctx, t["id"], BUYER, "r")
        self.provider.available = False
        ticketing.decide_refund(self.ctx, case["id"], SUPPORT, "approve", "ок")
        worker.run_until_idle(self.ctx)
        self.assertEqual(ticketing.get_ticket(self.ctx, t["id"], BUYER)["status"], "REFUNDED")  # доступ закрыт сразу
        self.assertEqual(ticketing.get_refund_case(self.ctx, case["id"], BUYER)["status"], "APPROVED")  # деньги ждут
        self.assertEqual(orders.refund_status(self.ctx, case["id"])["status"], "PENDING")
        self.provider.available = True
        self.clock.advance(self.ctx.settings.refund_backoff_max_seconds + 1)
        worker.run_until_idle(self.ctx)
        self.assertEqual(ticketing.get_refund_case(self.ctx, case["id"], BUYER)["status"], "EXECUTED")
        self.assertEqual(len(self.provider.refunds), 1)

    def test_rejected_refund_keeps_ticket(self):
        t = self.invite_and_accept(1)
        case = ticketing.request_refund(self.ctx, t["id"], BUYER, "r")
        ticketing.decide_refund(self.ctx, case["id"], SUPPORT, "reject", "поздно")
        self.assertEqual(ticketing.get_ticket(self.ctx, t["id"], BUYER)["status"], "ASSIGNED")
        self.assertEqual(ticketing.request_refund(self.ctx, t["id"], BUYER, "снова")["status"], "REQUESTED")

    def test_refund_after_use_needs_explicit_policy_decision(self):
        t = self.invite_and_accept(1)
        self.ctx.bus.publish(self.ctx, {"event_id": "u1", "type": "TicketUsed", "payload": {"ticket_id": t["id"]}})
        case = ticketing.request_refund(self.ctx, t["id"], BUYER, "r")
        with self.assertRaises(Conflict):
            ticketing.decide_refund(self.ctx, case["id"], SUPPORT, "approve", "ок")
        ticketing.decide_refund(self.ctx, case["id"], SUPPORT, "approve", "исключение", allow_used=True)

    def test_refund_permissions(self):
        t = self.invite_and_accept(1)
        with self.assertRaises(NotFound):
            ticketing.request_refund(self.ctx, t["id"], OUTSIDER, "r")
        with self.assertRaises(NotFound):  # владелец билета не покупатель заказа
            ticketing.request_refund(self.ctx, t["id"], employee(1), "r")
        case = ticketing.request_refund(self.ctx, t["id"], BUYER, "r")
        with self.assertRaises(Forbidden):
            ticketing.decide_refund(self.ctx, case["id"], BUYER, "approve", "x")

    def test_events_are_published_and_kept_in_outbox(self):
        t = self.invite_and_accept(1)
        worker.run_until_idle(self.ctx)
        with self.ctx.db.read() as c:
            types = [r[0] for r in c.execute("SELECT type FROM outbox WHERE published_at IS NOT NULL").fetchall()]
            pending = c.execute("SELECT COUNT(*) FROM outbox WHERE published_at IS NULL").fetchone()[0]
        for e in ("OrderPlaced", "PaymentConfirmed", "TicketsIssued", "InvitationSent", "TicketAssigned"):
            self.assertIn(e, types)
        self.assertEqual(pending, 0)

    def test_failed_handler_leaves_event_for_retry(self):
        calls = {"n": 0}

        def flaky(ctx, env):
            calls["n"] += 1
            if calls["n"] <= 2:  # run_once делает два прохода публикации
                raise RuntimeError("boom")
        self.ctx.bus.buses[0].subscribe("InvitationSent", flaky)
        ticketing.invite(self.ctx, self.oid, BUYER, "x@y.test")
        worker.run_once(self.ctx)
        with self.ctx.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM outbox WHERE type='InvitationSent' AND published_at IS NULL").fetchone()[0], 1)
        worker.run_once(self.ctx)
        with self.ctx.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM outbox WHERE type='InvitationSent' AND published_at IS NULL").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
