"""HTTP API (Flask). Контракт описан в docs/openapi.yaml, интерактивная документация на /docs."""
import hmac
import json
import logging
import os
import uuid

import requests
from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException

from . import auth, orders, ticketing, validation as v
from .db import many, one
from .errors import AppError, Conflict, Forbidden, NotFound, ServiceUnavailable, Unauthorized, Unprocessable
from .outbox import envelope, outbox_stats, requeue_event
from .security import verify_webhook
from .timeutil import iso

log = logging.getLogger("ticket_order.api")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXEMPT_FROM_QUEUE = ("/health", "/docs", "/openapi")
SWAGGER_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Ticket &amp; Order Service API</title>
<link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css"></head>
<body><div id="swagger-ui"></div>
<script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>window.ui = SwaggerUIBundle({url: "/openapi.json", dom_id: "#swagger-ui", persistAuthorization: true, tryItOutEnabled: true});</script>
</body></html>"""


def problem(status, title, detail="", retry_after=None, **extra):
    body = {"type": "about:blank", "title": title, "status": status, "detail": detail}
    body.update(extra)
    resp = jsonify(body)
    resp.status_code = status
    resp.headers["Content-Type"] = "application/problem+json"
    if retry_after:
        resp.headers["Retry-After"] = str(retry_after)
    return resp


def create_app(ctx):
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.config["ctx"] = ctx
    app.config["MAX_CONTENT_LENGTH"] = ctx.settings.max_body_bytes

    # ---------- ошибки ----------
    @app.errorhandler(AppError)
    def on_app_error(e):
        return problem(e.status, e.title, e.detail, e.retry_after, **e.extra)

    @app.errorhandler(HTTPException)
    def on_http_error(e):
        return problem(e.code or 500, e.name, "request rejected")

    @app.errorhandler(Exception)
    def on_error(e):
        log.exception("unhandled error")
        return problem(500, "Internal error", "unexpected error, see service logs")  # детали наружу не отдаём

    # ---------- очередь запросов и заголовки безопасности ----------
    @app.before_request
    def admission():
        """Не больше max_inflight запросов обрабатывается одновременно, остальные ждут; при долгом ожидании 503 + Retry-After."""
        if request.path.startswith(EXEMPT_FROM_QUEUE):
            return
        if not ctx.inflight.acquire(ctx.settings.inflight_wait_seconds):
            raise ServiceUnavailable("server is overloaded, retry later", retry_after=1)
        g.admitted = True

    @app.teardown_request
    def release(exc):
        if g.pop("admitted", False):
            ctx.inflight.release()

    @app.after_request
    def security_headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        if not request.path.startswith(("/docs", "/openapi")):
            resp.headers["Cache-Control"] = "no-store"
            resp.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
        return resp

    def actor():
        return auth.from_request(request, ctx)

    def body():
        data = request.get_json(silent=True)
        if data is None or not isinstance(data, dict):
            raise Unprocessable("JSON object body is required")
        return data

    # ---------- служебные ----------
    @app.get("/health")
    def health():
        with ctx.db.read() as c:
            c.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        stats = outbox_stats(ctx)
        return {"status": "ok" if stats["dead"] == 0 else "degraded", "outbox_pending": stats["pending"], "outbox_dead": stats["dead"],
                "max_inflight": ctx.settings.max_inflight, "catalog_cache_hits": getattr(ctx.catalog, "hits", None),
                "catalog_cache_misses": getattr(ctx.catalog, "misses", None)}

    @app.get("/docs")
    def docs():
        return Response(SWAGGER_HTML, mimetype="text/html")

    @app.get("/openapi.yaml")
    def openapi_yaml():
        with open(os.path.join(ROOT, "docs", "openapi.yaml"), encoding="utf-8") as f:
            return Response(f.read(), mimetype="application/yaml")

    @app.get("/openapi.json")
    def openapi_json():
        import yaml
        with open(os.path.join(ROOT, "docs", "openapi.yaml"), encoding="utf-8") as f:
            return jsonify(yaml.safe_load(f))

    # ---------- заказы и оплата ----------
    @app.post("/orders")
    def post_orders():
        a, data = actor(), body()
        key = request.headers.get("Idempotency-Key")
        if key:
            v.event_id(key, "Idempotency-Key")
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
        """Webhook провайдера. Подлинность подтверждается HMAC-подписью тела (заголовок X-Signature)."""
        raw = request.get_data()
        st = ctx.settings
        if st.webhook_verify and not verify_webhook(st.webhook_secret, request.headers.get("X-Signature", ""), raw,
                                                    tolerance=st.webhook_tolerance_seconds):
            raise Unauthorized("invalid or missing webhook signature")
        try:
            data = json.loads(raw)
        except ValueError:
            raise Unprocessable("JSON object body is required")
        if not isinstance(data, dict):
            raise Unprocessable("JSON object body is required")
        return jsonify(orders.handle_webhook(ctx, data))

    @app.get("/support/payments")
    def support_payments():
        status = request.args.get("status")
        if status is not None:
            v.slug(status, "status")
        return jsonify(orders.list_payments(ctx, actor(), status))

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
        return jsonify(ticketing.decide_refund(ctx, case_id, actor(), d.get("decision"), d.get("reason"), d.get("allow_used") is True))

    # ---------- события и поддержка ----------
    @app.post("/internal/events")
    def internal_events():
        """Вход для событий соседних сервисов (Access присылает TicketUsed). Защищён служебным токеном."""
        token = ctx.settings.internal_token
        if not token:
            raise ServiceUnavailable("internal endpoint is disabled: INTERNAL_TOKEN is not set")
        if not hmac.compare_digest(request.headers.get("X-Service-Token", ""), token):
            raise Forbidden("invalid service token")
        d = body()
        p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        if d.get("type") != "TicketUsed":
            raise Unprocessable("only TicketUsed events are accepted")
        v.event_id(d.get("event_id"), "event_id")
        v.slug(p.get("ticket_id"), "payload.ticket_id")
        env = {"event_id": d["event_id"], "type": "TicketUsed", "schema_version": 1, "occurred_at": iso(ctx.now()),
               "payload": {"ticket_id": p["ticket_id"]}}
        ticketing.on_ticket_used(ctx, env)
        return jsonify({"result": "accepted"}), 202

    @app.get("/support/events")
    def support_events():
        auth.require_support(actor())
        limit = min(max(int(request.args.get("limit", 100)), 1), 500)
        with ctx.db.read() as c:
            rows = many(c, "SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,))
        return jsonify([{**envelope(r), "row_id": r["id"], "published": r["published_at"] is not None, "attempts": r["attempts"],
                         "last_error": r["last_error"]} for r in rows])

    @app.post("/support/events/<int:row_id>/requeue")
    def support_requeue(row_id):
        auth.require_support(actor())
        if not requeue_event(ctx, row_id):
            raise Conflict("event not found or already published")
        return jsonify({"result": "requeued"})

    @app.get("/support/orders/<order_id>/timeline")
    def order_timeline(order_id):
        """Сага заказа: шаги по событиям и текущие состояния участников саги."""
        auth.require_support(actor())
        v.slug(order_id, "order_id")
        with ctx.db.read() as c:
            order = one(c, "SELECT * FROM orders_orders WHERE id=?", (order_id,))
            if not order:
                raise NotFound("order not found")
            ticket_ids = [r["id"] for r in many(c, "SELECT id FROM ticketing_tickets WHERE order_id=?", (order_id,))][:200]
            conds = " OR ".join(["payload LIKE ?"] * (1 + len(ticket_ids)))
            rows = many(c, f"SELECT type,created_at,published_at FROM outbox WHERE {conds} ORDER BY id",
                        tuple(f"%{i}%" for i in [order_id] + ticket_ids))
            pay = one(c, "SELECT status,review_reason FROM orders_payments WHERE order_id=? ORDER BY rowid DESC LIMIT 1", (order_id,))
            res = one(c, "SELECT status FROM orders_reservations WHERE order_id=?", (order_id,))
            tickets = many(c, "SELECT status,COUNT(*) AS n FROM ticketing_tickets WHERE order_id=? GROUP BY status", (order_id,))
            refunds = many(c, "SELECT status,COUNT(*) AS n FROM orders_refunds WHERE order_id=? GROUP BY status", (order_id,))
        return jsonify({"order_id": order_id,
                        "state": {"order": order["status"], "reservation": res and res["status"], "payment": pay,
                                  "tickets": {t["status"]: t["n"] for t in tickets}, "refunds": {r["status"]: r["n"] for r in refunds}},
                        "steps": [{"event": r["type"], "at": r["created_at"], "published": r["published_at"] is not None} for r in rows]})

    # ---------- демо: всё можно проверить из Swagger ----------
    if ctx.settings.demo_mode:
        from mocks.identity import create_blueprint
        app.register_blueprint(create_blueprint(ctx.settings))

        @app.post("/demo/simulate-payment")
        def demo_simulate_payment():
            """Просит мок провайдера отправить подписанный webhook по платежу заказа."""
            a, d = actor(), body()
            order = orders.get_order(ctx, v.slug(d.get("order_id"), "order_id"), a)
            scenario = d.get("scenario", "success")
            if scenario not in ("success", "duplicate", "stale_pending", "pending", "failed", "wrong_amount"):
                raise Unprocessable("scenario must be one of: success, duplicate, stale_pending, pending, failed, wrong_amount")
            pid = (order.get("payment") or {}).get("provider_payment_id")
            if not pid:
                raise Conflict("payment is not created at the provider yet: call POST /orders/{id}/payment")
            try:
                r = requests.post(f"{ctx.settings.payment_url}/admin/payments/{pid}/webhook", json={"scenario": scenario}, timeout=5)
            except requests.RequestException as exc:
                raise ServiceUnavailable(f"payment provider mock is unavailable: {exc}")
            return jsonify(r.json()), r.status_code

        @app.post("/demo/provider-availability")
        def demo_provider_availability():
            auth.require_support(actor())
            available = body().get("available")
            if not isinstance(available, bool):
                raise Unprocessable("available must be true or false")
            try:
                r = requests.post(f"{ctx.settings.payment_url}/admin/availability", json={"available": available}, timeout=5)
            except requests.RequestException as exc:
                raise ServiceUnavailable(f"payment provider mock is unavailable: {exc}")
            return jsonify(r.json()), r.status_code

        @app.post("/demo/ticket-used")
        def demo_ticket_used():
            """Имитация события TicketUsed от Access (проход на площадку)."""
            auth.require_support(actor())
            tid = v.slug(body().get("ticket_id"), "ticket_id")
            ticketing.on_ticket_used(ctx, {"event_id": "demo-" + str(uuid.uuid4()), "type": "TicketUsed", "schema_version": 1,
                                           "occurred_at": iso(ctx.now()), "payload": {"ticket_id": tid}})
            return jsonify({"result": "accepted"}), 202

    return app
