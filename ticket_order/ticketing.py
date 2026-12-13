"""Модуль Ticketing: билеты, приглашения, замена участника, возврат билета."""
import uuid

from . import audit
from .auth import owns_order, require_support
from .db import many, one
from .errors import Conflict, Forbidden, Gone, NotFound, Unprocessable
from .outbox import emit, inbox_once
from .timeutil import iso, plus

ISSUED, ASSIGNED, USED, REFUNDED = "ISSUED", "ASSIGNED", "USED", "REFUNDED"
SENT, ACCEPTED, REVOKED, INV_EXPIRED = "SENT", "ACCEPTED", "REVOKED", "EXPIRED"
REQUESTED, APPROVED, EXECUTED, REJECTED = "REQUESTED", "APPROVED", "EXECUTED", "REJECTED"


def register(bus):
    bus.subscribe("PaymentConfirmed", on_payment_confirmed)
    bus.subscribe("TicketUsed", on_ticket_used)
    bus.subscribe("RefundExecuted", on_refund_executed)


def _uid():
    return str(uuid.uuid4())


def _history(c, now, ticket_id, action, actor=None, reason=None, old=None, new=None):
    c.execute("INSERT INTO ticketing_history(ticket_id,action,actor,reason,old_value,new_value,at) VALUES(?,?,?,?,?,?,?)",
              (ticket_id, action, actor, reason, old, new, iso(now)))


def _ticket_view(t):
    return {k: t[k] for k in ("id", "order_id", "edition_id", "tariff_id", "kind", "status", "owner_account_id",
                              "buyer_account_id", "price_minor", "currency", "used_at", "version")}


# ---------- выпуск билетов (по событию PaymentConfirmed) ----------

def on_payment_confirmed(ctx, env):
    p, now = env["payload"], ctx.now()
    with ctx.db.tx() as c:
        if not inbox_once(c, now, "ticketing.issue", env["event_id"]):
            return
        if one(c, "SELECT 1 AS x FROM ticketing_tickets WHERE order_id=?", (p["order_id"],)):
            return  # билеты по заказу уже выпущены: дубль сообщения не создаёт лишних
        ids = []
        for _ in range(int(p["quantity"])):
            tid = _uid()
            ids.append(tid)
            c.execute("INSERT INTO ticketing_tickets(id,order_id,edition_id,tariff_id,kind,price_minor,currency,buyer_account_id,"
                      "organization,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tid, p["order_id"], p["edition_id"], p["tariff_id"], p["kind"], p["unit_price_minor"], p["currency"],
                       p["buyer_account_id"], p.get("organization"), ISSUED, iso(now), iso(now)))
            _history(c, now, tid, "issued", None, None, None, ISSUED)
        emit(c, now, "TicketsIssued", {"order_id": p["order_id"], "ticket_ids": ids, "quantity": len(ids),
                                       "buyer_account_id": p["buyer_account_id"]})


# ---------- чтение ----------

def _load_ticket(c, ticket_id, actor, buyer_only=False):
    t = one(c, "SELECT * FROM ticketing_tickets WHERE id=?", (ticket_id,))
    if not t:
        raise NotFound("ticket not found")
    is_buyer = owns_order(actor, {"buyer_account_id": t["buyer_account_id"], "organization": t["organization"]})
    is_owner = t["owner_account_id"] == actor.account_id
    if not (is_buyer or (is_owner and not buyer_only)):
        raise NotFound("ticket not found")
    return t


def get_ticket(ctx, ticket_id, actor):
    with ctx.db.read() as c:
        return _ticket_view(_load_ticket(c, ticket_id, actor))


def list_order_tickets(ctx, order_id, actor):
    with ctx.db.read() as c:
        o = one(c, "SELECT buyer_account_id, organization FROM orders_orders WHERE id=?", (order_id,))
        if not o or not owns_order(actor, o):
            raise NotFound("order not found")
        rows = many(c, "SELECT * FROM ticketing_tickets WHERE order_id=? ORDER BY rowid", (order_id,))
        return {"order_id": order_id, "tickets": [_ticket_view(t) for t in rows],
                "free_seats": sum(1 for t in rows if t["status"] == ISSUED)}


def list_my_tickets(ctx, actor):
    with ctx.db.read() as c:
        rows = many(c, "SELECT * FROM ticketing_tickets WHERE owner_account_id=? ORDER BY rowid", (actor.account_id,))
        return [_ticket_view(t) for t in rows]


def ticket_history(ctx, ticket_id, actor):
    require_support(actor)
    with ctx.db.read() as c:
        return many(c, "SELECT * FROM ticketing_history WHERE ticket_id=? ORDER BY id", (ticket_id,))


# ---------- приглашения ----------

def _inv_view(i):
    return {k: i[k] for k in ("id", "order_id", "ticket_id", "invitee_contact", "status", "expires_at", "accepted_by")}


def _create_invitation(c, now, ctx, order_id, ticket_id, contact, actor_id):
    iid = _uid()
    c.execute("INSERT INTO ticketing_invitations(id,order_id,ticket_id,invitee_contact,created_by,status,expires_at,created_at,updated_at) "
              "VALUES(?,?,?,?,?,?,?,?,?)", (iid, order_id, ticket_id, contact, actor_id, SENT,
                                           iso(plus(now, ctx.settings.invitation_ttl_seconds)), iso(now), iso(now)))
    emit(c, now, "InvitationSent", {"invitation_id": iid, "order_id": order_id, "ticket_id": ticket_id, "invitee_contact": contact})
    return iid


def invite(ctx, order_id, actor, contact):
    contact = (contact or "").strip().lower()
    if not contact:
        raise Unprocessable("invitee_contact is required")
    now = ctx.now()
    with ctx.db.tx() as c:
        o = one(c, "SELECT buyer_account_id, organization, status FROM orders_orders WHERE id=?", (order_id,))
        if not o or not owns_order(actor, o):
            raise NotFound("order not found")
        if not one(c, "SELECT 1 AS x FROM ticketing_tickets WHERE order_id=?", (order_id,)):
            raise Conflict("tickets are not issued yet: order is unpaid or issuing is in progress")
        if one(c, "SELECT 1 AS x FROM ticketing_invitations WHERE order_id=? AND invitee_contact=? AND status=? AND ticket_id IS NULL",
               (order_id, contact, SENT)):
            raise Conflict("an active invitation for this contact already exists")
        iid = _create_invitation(c, now, ctx, order_id, None, contact, actor.account_id)
        return _inv_view(one(c, "SELECT * FROM ticketing_invitations WHERE id=?", (iid,)))


def get_invitation(ctx, invitation_id, actor):
    with ctx.db.read() as c:
        i = one(c, "SELECT * FROM ticketing_invitations WHERE id=?", (invitation_id,))
        if not i:
            raise NotFound("invitation not found")
        o = one(c, "SELECT buyer_account_id, organization FROM orders_orders WHERE id=?", (i["order_id"],))
        if not (owns_order(actor, o) or (actor.email and actor.email == i["invitee_contact"])):
            raise NotFound("invitation not found")
        return _inv_view(i)


def accept_invitation(ctx, invitation_id, actor):
    now = ctx.now()
    with ctx.db.tx() as c:
        i = one(c, "SELECT * FROM ticketing_invitations WHERE id=?", (invitation_id,))
        if not i:
            raise NotFound("invitation not found")
        if not actor.email or actor.email != i["invitee_contact"]:
            raise Forbidden("the invitation was sent to another contact; sign in with the invited account")
        if i["status"] == ACCEPTED:
            raise Conflict("invitation is already accepted")
        if i["status"] == REVOKED:
            raise Conflict("invitation was revoked")
        if i["status"] == INV_EXPIRED or i["expires_at"] <= iso(now):
            raise Gone("invitation has expired")
        if i["ticket_id"]:  # приглашение под конкретное место (замена участника)
            t = one(c, "SELECT id FROM ticketing_tickets WHERE id=? AND status=?", (i["ticket_id"], ISSUED))
        else:               # общий пул: первое свободное место заказа, не закреплённое за другим приглашением
            t = one(c, "SELECT id FROM ticketing_tickets WHERE order_id=? AND status=? AND id NOT IN "
                       "(SELECT ticket_id FROM ticketing_invitations WHERE status=? AND ticket_id IS NOT NULL) ORDER BY rowid LIMIT 1",
                    (i["order_id"], ISSUED, SENT))
        if not t:
            raise Conflict("no free seat left for this order", code="no_free_seat")
        # условное обновление: место получает ровно один; в PostgreSQL здесь FOR UPDATE SKIP LOCKED
        cur = c.execute("UPDATE ticketing_tickets SET owner_account_id=?,status=?,version=version+1,updated_at=? WHERE id=? AND status=?",
                        (actor.account_id, ASSIGNED, iso(now), t["id"], ISSUED))
        if cur.rowcount != 1:
            raise Conflict("no free seat left for this order", code="no_free_seat")
        c.execute("UPDATE ticketing_invitations SET status=?,accepted_by=?,ticket_id=?,updated_at=? WHERE id=? AND status=?",
                  (ACCEPTED, actor.account_id, t["id"], iso(now), invitation_id, SENT))
        _history(c, now, t["id"], "assigned", actor.account_id, None, None, actor.account_id)
        emit(c, now, "TicketAssigned", {"ticket_id": t["id"], "order_id": i["order_id"], "owner_account_id": actor.account_id,
                                        "invitation_id": invitation_id})
        return _ticket_view(one(c, "SELECT * FROM ticketing_tickets WHERE id=?", (t["id"],)))


def revoke_invitation(ctx, invitation_id, actor):
    now = ctx.now()
    with ctx.db.tx() as c:
        i = one(c, "SELECT * FROM ticketing_invitations WHERE id=?", (invitation_id,))
        o = i and one(c, "SELECT buyer_account_id, organization FROM orders_orders WHERE id=?", (i["order_id"],))
        if not i or not owns_order(actor, o):
            raise NotFound("invitation not found")
        if c.execute("UPDATE ticketing_invitations SET status=?,updated_at=? WHERE id=? AND status=?", (REVOKED, iso(now), invitation_id, SENT)).rowcount != 1:
            raise Conflict(f"invitation is {i['status']}, only sent invitations can be revoked")
        emit(c, now, "InvitationRevoked", {"invitation_id": invitation_id, "order_id": i["order_id"]})
        return _inv_view(one(c, "SELECT * FROM ticketing_invitations WHERE id=?", (invitation_id,)))


def expire_invitations(ctx):
    now = ctx.now()
    with ctx.db.read() as c:
        ids = [r["id"] for r in many(c, "SELECT id FROM ticketing_invitations WHERE status=? AND expires_at<=?", (SENT, iso(now)))]
    n = 0
    for iid in ids:
        with ctx.db.tx() as c:
            if c.execute("UPDATE ticketing_invitations SET status=?,updated_at=? WHERE id=? AND status=?", (INV_EXPIRED, iso(now), iid, SENT)).rowcount == 1:
                i = one(c, "SELECT order_id FROM ticketing_invitations WHERE id=?", (iid,))
                emit(c, now, "InvitationExpired", {"invitation_id": iid, "order_id": i["order_id"]})
                n += 1
    return n


# ---------- замена участника ----------

def replace_participant(ctx, ticket_id, actor, new_contact):
    new_contact = (new_contact or "").strip().lower()
    if not new_contact:
        raise Unprocessable("invitee_contact is required")
    now = ctx.now()
    with ctx.db.tx() as c:
        t = _load_ticket(c, ticket_id, actor, buyer_only=True)
        if t["status"] == USED:
            raise Conflict("ticket was already used: replacement goes through support", code="ticket_used")
        if t["status"] != ASSIGNED:
            raise Conflict(f"ticket is {t['status']}: only assigned tickets can be replaced")
        c.execute("UPDATE ticketing_tickets SET owner_account_id=NULL,status=?,version=version+1,updated_at=? WHERE id=? AND status=?",
                  (ISSUED, iso(now), ticket_id, ASSIGNED))
        _history(c, now, ticket_id, "assignment_revoked", actor.account_id, "replace", t["owner_account_id"], None)
        emit(c, now, "AssignmentRevoked", {"ticket_id": ticket_id, "previous_owner_account_id": t["owner_account_id"]})
        iid = _create_invitation(c, now, ctx, t["order_id"], ticket_id, new_contact, actor.account_id)
        emit(c, now, "ParticipantReplaced", {"ticket_id": ticket_id, "previous_owner_account_id": t["owner_account_id"],
                                             "invitation_id": iid, "manual": False})
        return _inv_view(one(c, "SELECT * FROM ticketing_invitations WHERE id=?", (iid,)))


def support_replace(ctx, ticket_id, actor, new_owner_account_id, reason):
    require_support(actor)
    if not reason or not new_owner_account_id:
        raise Unprocessable("new_owner_account_id and reason are required")
    now = ctx.now()
    with ctx.db.tx() as c:
        t = one(c, "SELECT * FROM ticketing_tickets WHERE id=?", (ticket_id,))
        if not t:
            raise NotFound("ticket not found")
        if t["status"] == REFUNDED:
            raise Conflict("ticket was refunded")
        status = USED if t["status"] == USED else ASSIGNED
        c.execute("UPDATE ticketing_tickets SET owner_account_id=?,status=?,version=version+1,updated_at=? WHERE id=?",
                  (new_owner_account_id, status, iso(now), ticket_id))
        audit.write(c, now, actor.account_id, "support_replace", "ticket", ticket_id, t["owner_account_id"], new_owner_account_id, reason)
        _history(c, now, ticket_id, "support_replace", actor.account_id, reason, t["owner_account_id"], new_owner_account_id)
        emit(c, now, "ParticipantReplaced", {"ticket_id": ticket_id, "previous_owner_account_id": t["owner_account_id"],
                                             "owner_account_id": new_owner_account_id, "manual": True})
        return _ticket_view(one(c, "SELECT * FROM ticketing_tickets WHERE id=?", (ticket_id,)))


# ---------- использование билета (событие от Access) ----------

def on_ticket_used(ctx, env):
    p, now = env["payload"], ctx.now()
    with ctx.db.tx() as c:
        if not inbox_once(c, now, "ticketing.used", env["event_id"]):
            return
        if c.execute("UPDATE ticketing_tickets SET status=?,used_at=?,version=version+1,updated_at=? WHERE id=? AND status=?",
                     (USED, iso(now), iso(now), p["ticket_id"], ASSIGNED)).rowcount == 1:
            _history(c, now, p["ticket_id"], "used")


# ---------- возврат билета ----------

def _case_view(r):
    return {k: r[k] for k in ("id", "ticket_id", "order_id", "status", "amount_minor", "currency", "reason", "decision_reason")}


def request_refund(ctx, ticket_id, actor, reason):
    now = ctx.now()
    with ctx.db.tx() as c:
        t = _load_ticket(c, ticket_id, actor, buyer_only=True)
        if t["status"] == REFUNDED:
            raise Conflict("ticket is already refunded")
        if one(c, "SELECT 1 AS x FROM ticketing_refund_cases WHERE ticket_id=? AND status IN (?,?,?)", (ticket_id, REQUESTED, APPROVED, EXECUTED)):
            raise Conflict("a refund for this ticket is already in progress")
        rid = _uid()
        c.execute("INSERT INTO ticketing_refund_cases(id,ticket_id,order_id,requested_by,reason,status,amount_minor,currency,created_at,updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)", (rid, ticket_id, t["order_id"], actor.account_id, reason, REQUESTED, t["price_minor"],
                                                 t["currency"], iso(now), iso(now)))
        emit(c, now, "RefundRequested", {"refund_case_id": rid, "ticket_id": ticket_id, "order_id": t["order_id"]})
        return _case_view(one(c, "SELECT * FROM ticketing_refund_cases WHERE id=?", (rid,)))


def get_refund_case(ctx, case_id, actor):
    with ctx.db.read() as c:
        r = one(c, "SELECT * FROM ticketing_refund_cases WHERE id=?", (case_id,))
        if not r:
            raise NotFound("refund case not found")
        o = one(c, "SELECT buyer_account_id, organization FROM orders_orders WHERE id=?", (r["order_id"],))
        if not owns_order(actor, o):
            raise NotFound("refund case not found")
        return _case_view(r)


def decide_refund(ctx, case_id, actor, decision, reason, allow_used=False):
    require_support(actor)
    if decision not in ("approve", "reject"):
        raise Unprocessable("decision must be approve or reject")
    if not reason:
        raise Unprocessable("reason is required")
    now = ctx.now()
    with ctx.db.tx() as c:
        r = one(c, "SELECT * FROM ticketing_refund_cases WHERE id=?", (case_id,))
        if not r:
            raise NotFound("refund case not found")
        if r["status"] != REQUESTED:
            raise Conflict(f"refund case is {r['status']}")
        t = one(c, "SELECT * FROM ticketing_tickets WHERE id=?", (r["ticket_id"],))
        new_status = APPROVED if decision == "approve" else REJECTED
        if decision == "approve":
            if t["status"] == USED and not allow_used:
                raise Conflict("ticket was already used: refund needs allow_used=true (policy decision)", code="ticket_used")
            c.execute("UPDATE ticketing_tickets SET status=?,version=version+1,updated_at=? WHERE id=?", (REFUNDED, iso(now), t["id"]))
            _history(c, now, t["id"], "refunded", actor.account_id, reason, t["status"], REFUNDED)
        c.execute("UPDATE ticketing_refund_cases SET status=?,decided_by=?,decision_reason=?,updated_at=? WHERE id=? AND status=?",
                  (new_status, actor.account_id, reason, iso(now), case_id, REQUESTED))
        audit.write(c, now, actor.account_id, "refund_" + decision, "refund_case", case_id, REQUESTED, new_status, reason)
        if decision == "approve":
            emit(c, now, "RefundApproved", {"refund_case_id": case_id, "ticket_id": t["id"], "order_id": r["order_id"],
                                            "amount_minor": r["amount_minor"], "currency": r["currency"]})
            emit(c, now, "TicketRefunded", {"ticket_id": t["id"], "order_id": r["order_id"],
                                            "previous_owner_account_id": t["owner_account_id"]})
        else:
            emit(c, now, "RefundRejected", {"refund_case_id": case_id, "ticket_id": t["id"], "reason": reason})
        return _case_view(one(c, "SELECT * FROM ticketing_refund_cases WHERE id=?", (case_id,)))


def on_refund_executed(ctx, env):
    p, now = env["payload"], ctx.now()
    if not p.get("refund_case_id"):
        return
    with ctx.db.tx() as c:
        if not inbox_once(c, now, "ticketing.refund_executed", env["event_id"]):
            return
        c.execute("UPDATE ticketing_refund_cases SET status=?,updated_at=? WHERE id=? AND status=?",
                  (EXECUTED, iso(now), p["refund_case_id"], APPROVED))
