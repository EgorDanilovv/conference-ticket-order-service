"""HTTP API (Flask). Контракт описан в docs/openapi.yaml."""
import json
import logging
import uuid

from flask import Flask, jsonify, request

from . import auth, orders, ticketing
from .db import many, one
from .errors import AppError, Conflict, Unprocessable
from .outbox import envelope
from .timeutil import iso

log = logging.getLogger("ticket_order.api")


def problem(status, title, detail="", **extra):
    body = {"type": "about:blank", "title": title, "status": status, "detail": detail}
    body.update(extra)
    resp = jsonify(body)
    resp.status_code = status
    resp.headers["Content-Type"] = "application/problem+json"
    return resp


def create_app(ctx):
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.config["ctx"] = ctx

    @app.errorhandler(AppError)
    def on_app_error(e):
        return problem(e.status, e.title, e.detail, **e.extra)

    @app.errorhandler(404)
    def on_404(e):
        return problem(404, "Not found", "no such route")

    @app.errorhandler(405)
    def on_405(e):
        return problem(405, "Method not allowed")

    @app.errorhandler(Exception)
    def on_error(e):
        log.exception("unhandled error")
        return problem(500, "Internal error", "unexpected error, see service logs")

    def actor():
        return auth.from_headers(request.headers)

    def body():
        data = request.get_json(silent=True)
        if data is None or not isinstance(data, dict):
            raise Unprocessable("JSON object body is required")
        return data

    @app.get("/health")
    def health():
        with ctx.db.read() as c:
            c.execute("SELECT 1")
        return {"status": "ok"}

    # ---------- заказы и оплата ----------
    @app.post("/orders")
    def post_orders():
        a, data = actor(), body()
        key = request.headers.get("Idempotency-Key")
        if key:
            h = orders.request_hash(data)
            with ctx.db.tx() as c:
                row = one(c, "SELECT * FROM idempotency_keys WHERE key=? AND account_id=?", (key, a.account_id))
                if row is None:
                    c.execute("INSERT INTO idempotency_keys(key,account_id,request_hash,status_code,response_json) VALUES(?,?,?,?,?)",
                              (key, a.account_id, h, 0, ""))
            if row is not None:
                if row["request_hash"] != h:
                    raise Unprocessable("Idempotency-Key was already used with a different request body")
                if row["status_code"] == 0:
                    raise Conflict("a request with this Idempotency-Key is still being processed")
                resp = jsonify(json.loads(row["response_json"]))
                resp.status_code = row["status_code"]
                resp.headers["Idempotent-Replay"] = "true"
                return resp
        try:
            result = orders.place_order(ctx, a, data.get("edition_id"), data.get("tariff_id"), data.get("quantity"), data.get("organization"))
        except BaseException:
            if key:
                with ctx.db.tx() as c:
                    c.execute("DELETE FROM idempotency_keys WHERE key=? AND account_id=? AND status_code=0", (key, a.account_id))
            raise
        if key:
            with ctx.db.tx() as c:
                c.execute("UPDATE idempotency_keys SET status_code=?,response_json=? WHERE key=? AND account_id=?",
                          (201, json.dumps(result, ensure_ascii=False), key, a.account_id))
        resp = jsonify(result)
        resp.status_code = 201
        return resp

    @app.get("/orders")
    def get_orders():
        return jsonify(orders.list_orders(ctx, actor()))

    @app.get("/orders/<order_id>")
    def get_order(order_id):
        return jsonify(orders.get_order(ctx, order_id, actor()))

    @app.post("/orders/<order_id>/payment")
    def post_payment(order_id):
        a = actor()
        orders.get_order(ctx, order_id, a)
        orders.ensure_payment_session(ctx, order_id, a)
        return jsonify(orders.get_order(ctx, order_id, a))

    @app.post("/orders/<order_id>/invoice")
    def post_invoice(order_id):
        return jsonify(orders.invoice(ctx, order_id, actor()))

    @app.post("/orders/<order_id>/cancel")
    def post_cancel(order_id):
        return jsonify(orders.cancel_order(ctx, order_id, actor()))

    @app.post("/payments/webhook")
    def post_webhook():
        return jsonify(orders.handle_webhook(ctx, body()))

    @app.get("/support/payments")
    def support_payments():
        return jsonify(orders.list_payments(ctx, actor(), request.args.get("status")))

    @app.post("/support/payments/<payment_id>/resolve")
    def support_resolve(payment_id):
        d = body()
        return jsonify(orders.resolve_payment(ctx, payment_id, actor(), d.get("decision"), d.get("reason")))

    # ---------- билеты и места ----------
    @app.get("/orders/<order_id>/tickets")
    def order_tickets(order_id):
        return jsonify(ticketing.list_order_tickets(ctx, order_id, actor()))

    @app.get("/me/tickets")
    def my_tickets():
        return jsonify(ticketing.list_my_tickets(ctx, actor()))

    @app.get("/tickets/<ticket_id>")
    def get_ticket(ticket_id):
        return jsonify(ticketing.get_ticket(ctx, ticket_id, actor()))

    @app.get("/support/tickets/<ticket_id>/history")
    def ticket_history(ticket_id):
        return jsonify(ticketing.ticket_history(ctx, ticket_id, actor()))

    @app.post("/orders/<order_id>/invitations")
    def post_invitation(order_id):
        resp = jsonify(ticketing.invite(ctx, order_id, actor(), body().get("invitee_contact")))
        resp.status_code = 201
        return resp

    @app.get("/invitations/<invitation_id>")
    def get_invitation(invitation_id):
        return jsonify(ticketing.get_invitation(ctx, invitation_id, actor()))

    @app.post("/invitations/<invitation_id>/accept")
    def accept(invitation_id):
        return jsonify(ticketing.accept_invitation(ctx, invitation_id, actor()))

    @app.post("/invitations/<invitation_id>/revoke")
    def revoke(invitation_id):
        return jsonify(ticketing.revoke_invitation(ctx, invitation_id, actor()))

    @app.post("/tickets/<ticket_id>/replace")
    def replace(ticket_id):
        resp = jsonify(ticketing.replace_participant(ctx, ticket_id, actor(), body().get("invitee_contact")))
        resp.status_code = 201
        return resp

    @app.post("/support/tickets/<ticket_id>/replace")
    def support_replace(ticket_id):
        d = body()
        return jsonify(ticketing.support_replace(ctx, ticket_id, actor(), d.get("new_owner_account_id"), d.get("reason")))

    @app.post("/tickets/<ticket_id>/refund-requests")
    def refund_request(ticket_id):
        resp = jsonify(ticketing.request_refund(ctx, ticket_id, actor(), body().get("reason")))
        resp.status_code = 201
        return resp

    @app.get("/refund-cases/<case_id>")
    def refund_case(case_id):
        return jsonify(ticketing.get_refund_case(ctx, case_id, actor()))

    @app.post("/support/refund-cases/<case_id>/decision")
    def refund_decision(case_id):
        d = body()
        return jsonify(ticketing.decide_refund(ctx, case_id, actor(), d.get("decision"), d.get("reason"), bool(d.get("allow_used"))))

    # ---------- события ----------
    @app.post("/internal/events")
    def internal_events():
        """Вход для событий от других сервисов. Access присылает TicketUsed."""
        d = body()
        if d.get("type") != "TicketUsed" or not d.get("event_id") or not (d.get("payload") or {}).get("ticket_id"):
            raise Unprocessable("expected {event_id, type: TicketUsed, payload: {ticket_id}}")
        env = {"event_id": d["event_id"], "type": "TicketUsed", "schema_version": 1, "occurred_at": iso(ctx.now()), "payload": d["payload"]}
        ticketing.on_ticket_used(ctx, env)
        return jsonify({"result": "accepted"}), 202

    @app.get("/support/events")
    def support_events():
        auth.require_support(actor())
        limit = min(int(request.args.get("limit", 100)), 500)
        with ctx.db.read() as c:
            rows = many(c, "SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,))
        return jsonify([{**envelope(r), "published": r["published_at"] is not None, "attempts": r["attempts"]} for r in rows])

    return app
