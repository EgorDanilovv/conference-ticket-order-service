"""Модуль Orders & Payments: заказ, резерв квоты, оплата, возврат денег."""
import hashlib
import json
import uuid

from . import audit, validation as v
from .auth import owns_order, require_support
from .db import many, one
from .errors import (CatalogUnavailable, Conflict, NotFound, ProviderUnavailable, ServiceUnavailable,
                     Unprocessable)
from .outbox import emit, inbox_once
from .timeutil import iso, plus

AWAITING, PAID, EXPIRED, CANCELLED = "AWAITING_PAYMENT", "PAID", "EXPIRED", "CANCELLED"
P_NEW, P_PENDING, P_CONFIRMED, P_REVIEW, P_FAILED = "NEW", "PENDING", "CONFIRMED", "UNDER_REVIEW", "FAILED"
P_REFUND_PENDING, P_REFUNDED = "REFUND_PENDING", "REFUNDED"


def register(bus):
    bus.subscribe("RefundApproved", on_refund_approved)


def _uid():
    return str(uuid.uuid4())


# ---------- чтение ----------

def _order_payload(conn, order):
    pay = one(conn, "SELECT id,status,provider_payment_id,pay_url,review_reason FROM orders_payments "
                    "WHERE order_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (order["id"],))
    out = dict(order)
    out.pop("quota_key", None)
    out["payment"] = pay
    out["reservation"] = one(conn, "SELECT status,quantity,expires_at FROM orders_reservations WHERE order_id=?", (order["id"],))
    return out


def _load_order(conn, order_id, actor):
    order = one(conn, "SELECT * FROM orders_orders WHERE id=?", (order_id,))
    if not order or not owns_order(actor, order):
        raise NotFound("order not found")  # чужой заказ не раскрываем
    return order


def get_order(ctx, order_id, actor):
    with ctx.db.read() as c:
        return _order_payload(c, _load_order(c, order_id, actor))


def list_orders(ctx, actor):
    with ctx.db.read() as c:
        rows = many(c, "SELECT * FROM orders_orders WHERE buyer_account_id=? OR (organization IS NOT NULL AND organization=?) "
                       "ORDER BY created_at DESC", (actor.account_id, actor.organization or ""))
        return [_order_payload(c, r) for r in rows]


# ---------- оформление ----------

def request_hash(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def place_order(ctx, actor, edition_id, tariff_id, quantity, organization=None):
    edition_id, tariff_id = v.slug(edition_id, "edition_id"), v.slug(tariff_id, "tariff_id")
    organization = v.text(organization, "organization", 120, required=False)
    quantity = v.integer(quantity, "quantity", 1, ctx.settings.max_quantity_per_order)
    ctx.check_backlog()
    try:
        tariff = ctx.catalog.get_tariff(edition_id, tariff_id)
    except CatalogUnavailable as exc:
        raise ServiceUnavailable(f"catalog is unavailable: {exc}")
    now = ctx.now()
    order_id = _uid()
    unit = int(tariff["price_minor"])
    kind = tariff.get("kind", "online")
    limit = tariff.get("offline_limit") if kind == "offline" else None
    quota_key = f"{edition_id}:{tariff_id}" if limit is not None else None
    with ctx.db.tx() as c:
        if quota_key:
            c.execute("INSERT OR IGNORE INTO orders_quota(key,limit_total,reserved,sold) VALUES(?,?,0,0)", (quota_key, int(limit)))
            c.execute("UPDATE orders_quota SET limit_total=? WHERE key=?", (int(limit), quota_key))
            cur = c.execute("UPDATE orders_quota SET reserved=reserved+? WHERE key=? AND reserved+sold+? <= limit_total",
                            (quantity, quota_key, quantity))
            if cur.rowcount != 1:
                raise Unprocessable("not enough offline seats left for this tariff", code="quota_exhausted")
        c.execute(
            "INSERT INTO orders_orders(id,buyer_account_id,organization,edition_id,tariff_id,kind,quantity,unit_price_minor,"
            "total_minor,currency,status,quota_key,pay_before,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (order_id, actor.account_id, organization, edition_id, tariff_id, kind, quantity, unit, unit * quantity,
             tariff.get("currency", "RUB"), AWAITING, quota_key,
             iso(plus(now, ctx.settings.reservation_ttl_seconds)), iso(now), iso(now)))
        c.execute("INSERT INTO orders_payments(id,order_id,amount_minor,currency,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                  (_uid(), order_id, unit * quantity, tariff.get("currency", "RUB"), P_NEW, iso(now), iso(now)))
        c.execute("INSERT INTO orders_reservations(order_id,quota_key,quantity,status,expires_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                  (order_id, quota_key, quantity, "ACTIVE", iso(plus(now, ctx.settings.reservation_ttl_seconds)), iso(now), iso(now)))
        emit(c, now, "OrderPlaced", {"order_id": order_id, "buyer_account_id": actor.account_id, "organization": organization,
                                      "edition_id": edition_id, "tariff_id": tariff_id, "quantity": quantity,
                                      "unit_price_minor": unit, "total_minor": unit * quantity})
        if quota_key:
            emit(c, now, "ReservationCreated", {"order_id": order_id, "quota_key": quota_key, "quantity": quantity})
    try:
        ensure_payment_session(ctx, order_id)
    except ServiceUnavailable:
        pass  # заказ сохранён; оплату можно запросить повторно
    return get_order(ctx, order_id, actor)


def ensure_payment_session(ctx, order_id, actor=None):
    """Создаёт платёж у провайдера. При недоступности заказ и резерв остаются, повтор возможен позже."""
    with ctx.db.read() as c:
        order = one(c, "SELECT * FROM orders_orders WHERE id=?", (order_id,))
        if actor is not None and (not order or not owns_order(actor, order)):
            raise NotFound("order not found")
        if not order:
            raise NotFound("order not found")
        if order["status"] != AWAITING:
            raise Conflict(f"order is {order['status']}, payment cannot be created")
        pay = one(c, "SELECT * FROM orders_payments WHERE order_id=? AND status IN (?,?) ORDER BY rowid DESC LIMIT 1",
                  (order_id, P_NEW, P_PENDING))
    if pay is None:  # предыдущая попытка завершилась ошибкой: новая попытка оплаты
        now = ctx.now()
        with ctx.db.tx() as c:
            pid = _uid()
            c.execute("INSERT INTO orders_payments(id,order_id,amount_minor,currency,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                      (pid, order_id, order["total_minor"], order["currency"], P_NEW, iso(now), iso(now)))
        pay = {"id": pid, "status": P_NEW, "provider_payment_id": None}
    if pay["status"] == P_PENDING and pay["provider_payment_id"]:
        return pay
    try:
        res = ctx.provider.create_payment(pay["id"], order_id, order["total_minor"], order["currency"])
    except ProviderUnavailable as exc:
        raise ServiceUnavailable(f"payment provider is unavailable: {exc}")
    with ctx.db.tx() as c:
        c.execute("UPDATE orders_payments SET provider_payment_id=?,pay_url=?,status=?,updated_at=? WHERE id=? AND status=?",
                  (res["provider_payment_id"], res.get("pay_url"), P_PENDING, iso(ctx.now()), pay["id"], P_NEW))
    return {**pay, "status": P_PENDING, "provider_payment_id": res["provider_payment_id"]}


def invoice(ctx, order_id, actor):
    now = ctx.now()
    with ctx.db.tx() as c:
        o = _load_order(c, order_id, actor)
        if not o["organization"]:
            raise Unprocessable("invoice is issued only for orders made on behalf of an organization")
        if o["status"] in (CANCELLED, EXPIRED):
            raise Conflict(f"order is {o['status']}")
        if not o["invoice_number"]:
            number = "INV-" + o["id"][:8].upper()
            c.execute("UPDATE orders_orders SET invoice_number=?,updated_at=? WHERE id=?", (number, iso(now), o["id"]))
            emit(c, now, "InvoiceIssued", {"order_id": o["id"], "invoice_number": number, "organization": o["organization"]})
            o["invoice_number"] = number
    return {"number": o["invoice_number"], "organization": o["organization"], "order_id": o["id"],
            "items": [{"tariff_id": o["tariff_id"], "quantity": o["quantity"], "unit_price_minor": o["unit_price_minor"]}],
            "total_minor": o["total_minor"], "currency": o["currency"], "pay_before": o["pay_before"]}


# ---------- отмена и срок ----------

def _release(conn, order, now):
    if order["quota_key"]:
        conn.execute("UPDATE orders_quota SET reserved=reserved-? WHERE key=?", (order["quantity"], order["quota_key"]))
    conn.execute("UPDATE orders_reservations SET status='RELEASED',updated_at=? WHERE order_id=? AND status='ACTIVE'", (iso(now), order["id"]))


def _convert_reservation(conn, order_id, now):
    conn.execute("UPDATE orders_reservations SET status='CONVERTED',updated_at=? WHERE order_id=?", (iso(now), order_id))


def cancel_order(ctx, order_id, actor):
    now = ctx.now()
    with ctx.db.tx() as c:
        o = _load_order(c, order_id, actor)
        cur = c.execute("UPDATE orders_orders SET status=?,updated_at=? WHERE id=? AND status=?",
                        (CANCELLED, iso(now), order_id, AWAITING))
        if cur.rowcount != 1:
            raise Conflict(f"order is {o['status']}, only unpaid orders can be cancelled")
        _release(c, o, now)
        emit(c, now, "OrderCancelled", {"order_id": order_id})
        emit(c, now, "ReservationReleased", {"order_id": order_id, "reason": "cancelled", "quantity": o["quantity"]})
    return get_order(ctx, order_id, actor)


def expire_reservations(ctx):
    now = ctx.now()
    with ctx.db.read() as c:
        due = [r["id"] for r in many(c, "SELECT id FROM orders_orders WHERE status=? AND pay_before<=?", (AWAITING, iso(now)))]
    n = 0
    for oid in due:
        with ctx.db.tx() as c:
            o = one(c, "SELECT * FROM orders_orders WHERE id=?", (oid,))
            cur = c.execute("UPDATE orders_orders SET status=?,updated_at=? WHERE id=? AND status=?", (EXPIRED, iso(now), oid, AWAITING))
            if cur.rowcount != 1:
                continue  # оплата успела раньше
            _release(c, o, now)
            emit(c, now, "OrderExpired", {"order_id": oid})
            emit(c, now, "ReservationReleased", {"order_id": oid, "reason": "expired", "quantity": o["quantity"]})
            n += 1
    return n


# ---------- оплата ----------

def _sell(conn, order, from_reserved):
    if not order["quota_key"]:
        return True
    q, k = order["quantity"], order["quota_key"]
    if from_reserved:
        conn.execute("UPDATE orders_quota SET reserved=reserved-?,sold=sold+? WHERE key=?", (q, q, k))
        return True
    cur = conn.execute("UPDATE orders_quota SET sold=sold+? WHERE key=? AND reserved+sold+? <= limit_total", (q, k, q))
    return cur.rowcount == 1


def _confirm_event(order, payment_id, manual):
    return {"order_id": order["id"], "payment_id": payment_id, "buyer_account_id": order["buyer_account_id"],
            "organization": order["organization"], "edition_id": order["edition_id"], "tariff_id": order["tariff_id"],
            "kind": order["kind"], "quantity": order["quantity"], "unit_price_minor": order["unit_price_minor"],
            "currency": order["currency"], "manual": manual}


def _to_review(conn, now, payment, reason):
    conn.execute("UPDATE orders_payments SET status=?,review_reason=?,updated_at=? WHERE id=?", (P_REVIEW, reason, iso(now), payment["id"]))
    emit(conn, now, "PaymentUnderReview", {"payment_id": payment["id"], "order_id": payment["order_id"], "reason": reason})


def handle_webhook(ctx, p):
    v.event_id(p.get("event_id"), "event_id")
    v.event_id(p.get("provider_payment_id"), "provider_payment_id")
    if p.get("status") not in ("pending", "succeeded", "failed"):
        raise Unprocessable("status must be pending, succeeded or failed")
    v.integer(p.get("amount_minor"), "amount_minor", 0, required=False)
    if p.get("currency") is not None:
        v.currency(p["currency"], "currency")
    now = ctx.now()
    with ctx.db.tx() as c:
        if c.execute("INSERT OR IGNORE INTO orders_webhooks(event_id,received_at) VALUES(?,?)", (p["event_id"], iso(now))).rowcount != 1:
            return {"result": "duplicate"}
        pay = one(c, "SELECT * FROM orders_payments WHERE provider_payment_id=?", (p["provider_payment_id"],))
        if not pay:
            result = "unknown_payment"
        else:
            result = _apply_webhook(c, now, pay, p)
        c.execute("UPDATE orders_webhooks SET result=? WHERE event_id=?", (result, p["event_id"]))
    return {"result": result}


def _apply_webhook(c, now, pay, p):
    st = p["status"]
    if pay["status"] not in (P_NEW, P_PENDING):
        return "ignored"  # подтверждённый платёж не откатывается запоздавшим сообщением
    if st == "pending":
        return "pending_noted"
    if st == "failed":
        c.execute("UPDATE orders_payments SET status=?,updated_at=? WHERE id=?", (P_FAILED, iso(now), pay["id"]))
        return "failed_recorded"
    order = one(c, "SELECT * FROM orders_orders WHERE id=?", (pay["order_id"],))
    if p.get("amount_minor") != order["total_minor"] or p.get("currency", order["currency"]) != order["currency"]:
        _to_review(c, now, pay, "amount_mismatch")
        return "under_review"
    if order["status"] != AWAITING:
        _to_review(c, now, pay, {"EXPIRED": "reservation_released", "PAID": "duplicate_payment"}.get(order["status"], "order_" + order["status"].lower()))
        return "under_review"
    cur = c.execute("UPDATE orders_orders SET status=?,updated_at=? WHERE id=? AND status=?", (PAID, iso(now), order["id"], AWAITING))
    if cur.rowcount != 1:
        _to_review(c, now, pay, "order_changed")
        return "under_review"
    _sell(c, order, from_reserved=True)
    _convert_reservation(c, order["id"], now)
    c.execute("UPDATE orders_payments SET status=?,updated_at=? WHERE id=?", (P_CONFIRMED, iso(now), pay["id"]))
    emit(c, now, "PaymentConfirmed", _confirm_event(order, pay["id"], False))
    return "confirmed"


def list_payments(ctx, actor, status=None):
    require_support(actor)
    with ctx.db.read() as c:
        if status:
            return many(c, "SELECT * FROM orders_payments WHERE status=? ORDER BY created_at", (status,))
        return many(c, "SELECT * FROM orders_payments ORDER BY created_at DESC LIMIT 200")


def resolve_payment(ctx, payment_id, actor, decision, reason):
    require_support(actor)
    if decision not in ("issue_tickets", "refund"):
        raise Unprocessable("decision must be issue_tickets or refund")
    reason = v.text(reason, "reason", 500, multiline=True)
    now = ctx.now()
    with ctx.db.tx() as c:
        pay = one(c, "SELECT * FROM orders_payments WHERE id=?", (payment_id,))
        if not pay:
            raise NotFound("payment not found")
        if pay["status"] != P_REVIEW:
            raise Conflict(f"payment is {pay['status']}, only UNDER_REVIEW payments can be resolved")
        order = one(c, "SELECT * FROM orders_orders WHERE id=?", (pay["order_id"],))
        if decision == "issue_tickets":
            if order["status"] == PAID:
                raise Conflict("tickets for this order are already paid; choose refund")
            if order["status"] == AWAITING:
                _sell(c, order, from_reserved=True)
            elif not _sell(c, order, from_reserved=False):
                raise Conflict("seats are no longer available; choose refund")
            c.execute("UPDATE orders_orders SET status=?,updated_at=? WHERE id=?", (PAID, iso(now), order["id"]))
            _convert_reservation(c, order["id"], now)
            c.execute("UPDATE orders_payments SET status=?,updated_at=? WHERE id=?", (P_CONFIRMED, iso(now), payment_id))
            emit(c, now, "PaymentConfirmed", _confirm_event(order, payment_id, True))
        else:
            c.execute("UPDATE orders_payments SET status=?,updated_at=? WHERE id=?", (P_REFUND_PENDING, iso(now), payment_id))
            c.execute("INSERT INTO orders_refunds(id,order_id,payment_id,ticket_id,amount_minor,currency,status,next_attempt_at,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?)", ("payment-refund-" + payment_id, order["id"], payment_id, None,
                                                    pay["amount_minor"], pay["currency"], "PENDING", iso(now), iso(now), iso(now)))
        audit.write(c, now, actor.account_id, "resolve_payment:" + decision, "payment", payment_id, pay["status"], "resolved", reason)
        emit(c, now, "PaymentResolved", {"payment_id": payment_id, "order_id": order["id"], "decision": decision})
    with ctx.db.read() as c:
        return one(c, "SELECT * FROM orders_payments WHERE id=?", (payment_id,))


# ---------- возвраты денег ----------

def on_refund_approved(ctx, env):
    p, now = env["payload"], ctx.now()
    with ctx.db.tx() as c:
        if not inbox_once(c, now, "orders.refund", env["event_id"]):
            return
        pay = one(c, "SELECT * FROM orders_payments WHERE order_id=? AND status IN (?,?) ORDER BY rowid DESC LIMIT 1",
                  (p["order_id"], P_CONFIRMED, P_REFUND_PENDING))
        if not pay:
            raise Conflict(f"no confirmed payment for order {p['order_id']}")
        c.execute("INSERT OR IGNORE INTO orders_refunds(id,order_id,payment_id,ticket_id,amount_minor,currency,status,next_attempt_at,created_at,updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)", (p["refund_case_id"], p["order_id"], pay["id"], p["ticket_id"], p["amount_minor"],
                                                  p["currency"], "PENDING", iso(now), iso(now), iso(now)))


def process_refunds(ctx):
    now = ctx.now()
    with ctx.db.read() as c:
        due = many(c, "SELECT r.*, p.provider_payment_id FROM orders_refunds r JOIN orders_payments p ON p.id=r.payment_id "
                      "WHERE r.status='PENDING' AND r.next_attempt_at<=? ORDER BY r.rowid", (iso(now),))
    done = 0
    for r in due:
        try:
            ctx.provider.refund(r["id"], r["provider_payment_id"], r["amount_minor"])
        except ProviderUnavailable as exc:
            delay = min(ctx.settings.refund_backoff_base_seconds * 2 ** r["attempts"], ctx.settings.refund_backoff_max_seconds)
            with ctx.db.tx() as c:
                c.execute("UPDATE orders_refunds SET attempts=attempts+1,last_error=?,next_attempt_at=?,updated_at=? WHERE id=? AND status='PENDING'",
                          (str(exc)[:300], iso(plus(now, delay)), iso(now), r["id"]))
            continue
        with ctx.db.tx() as c:
            if c.execute("UPDATE orders_refunds SET status='EXECUTED',updated_at=? WHERE id=? AND status='PENDING'", (iso(now), r["id"])).rowcount != 1:
                continue
            if r["ticket_id"] is None:
                c.execute("UPDATE orders_payments SET status=?,updated_at=? WHERE id=?", (P_REFUNDED, iso(now), r["payment_id"]))
            emit(c, now, "RefundExecuted", {"refund_id": r["id"], "refund_case_id": r["id"] if r["ticket_id"] else None,
                                            "ticket_id": r["ticket_id"], "order_id": r["order_id"], "amount_minor": r["amount_minor"]})
        done += 1
    return done


def refund_status(ctx, refund_id):
    with ctx.db.read() as c:
        return one(c, "SELECT * FROM orders_refunds WHERE id=?", (refund_id,))
