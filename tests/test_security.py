"""Безопасность: пароли, токены, роли, подпись webhook, защита от инъекций, ограничения."""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from ticket_order import worker
from ticket_order.api import create_app
from ticket_order.config import Settings
from ticket_order.context import build_context
from ticket_order.security import jwt_decode, jwt_encode, sign_webhook
from tests.helpers import FakeCatalog, FakeClock, FakeProvider

SECRET = "unit-test-jwt-secret-0123456789abcdef"
WH_SECRET = "unit-test-webhook-secret"
GOOD_PW = "correct horse battery 42"


def make(**kw):
    d = tempfile.mkdtemp()
    s = Settings(db_path=os.path.join(d, "t.db"), identity_db_path=os.path.join(d, "id.db"), worker_embedded=False,
                 auth_mode="jwt", jwt_secret=SECRET, webhook_secret=WH_SECRET, demo_mode=True, internal_token="svc-token", **kw)
    catalog, provider = FakeCatalog(5), FakeProvider()
    with mock.patch.dict(os.environ, {"DEMO_SUPPORT_EMAIL": "support@demo.test", "DEMO_SUPPORT_PASSWORD": "Support-demo-2026!"}):
        ctx = build_context(s, catalog=catalog, provider=provider, clock=FakeClock())
        app = create_app(ctx)
    return ctx, app.test_client(), s, d


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.ctx, self.c, self.settings, self.dir = make()

    # ---------- вспомогательное ----------
    def register(self, email, password=GOOD_PW, org=None, **extra):
        return self.c.post("/auth/register", json={"email": email, "password": password, "organization": org, **extra})

    def login(self, email, password=GOOD_PW):
        return self.c.post("/auth/login", json={"email": email, "password": password})

    def token(self, email, org=None):
        self.assertEqual(self.register(email, org=org).status_code, 201)
        return self.login(email).json["access_token"]

    def auth(self, token):
        return {"Authorization": "Bearer " + token}

    def claims(self, **over):
        now = int(time.time())
        base = {"sub": "acc-1", "email": "a@b.test", "role": "participant", "iss": self.settings.jwt_issuer,
                "aud": self.settings.jwt_audience, "iat": now, "exp": now + 600}
        base.update(over)
        return base

    # ---------- пароли ----------
    def test_password_policy(self):
        for pw, why in (("short1", "слишком короткий"), ("a" * 129, "слишком длинный"), ("password12345", "частый"),
                        ("buyer@corp.test", "совпадает с почтой"), (12345678901234, "не строка")):
            r = self.register("buyer@corp.test", pw)
            self.assertEqual(r.status_code, 422, why)
        self.assertEqual(self.register("buyer@corp.test").status_code, 201)
        self.assertEqual(self.register("buyer@corp.test").status_code, 409)  # повторная регистрация

    def test_password_is_stored_only_as_salted_hash(self):
        self.register("hash@corp.test")
        self.register("hash2@corp.test")  # тот же пароль у другого пользователя
        rows = sqlite3.connect(self.settings.identity_db_path).execute("SELECT password_hash FROM identity_users WHERE email LIKE 'hash%'").fetchall()
        hashes = [r[0] for r in rows]
        self.assertTrue(all(h.startswith("scrypt$") and GOOD_PW not in h for h in hashes))
        self.assertNotEqual(hashes[0], hashes[1])  # соль разная
        # сервис заказов не открывает хранилище паролей и не знает его пути
        self.assertNotEqual(self.settings.db_path, self.settings.identity_db_path)
        with sqlite3.connect(self.settings.db_path) as c:
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("identity_users", tables)

    def test_login_does_not_reveal_whether_user_exists_and_locks_after_failures(self):
        self.register("lock@corp.test")
        wrong = self.login("lock@corp.test", "wrong password 123")
        unknown = self.login("nobody@corp.test", "wrong password 123")
        self.assertEqual((wrong.status_code, unknown.status_code), (401, 401))
        self.assertEqual(wrong.json["detail"], unknown.json["detail"])
        for _ in range(4):
            self.login("lock@corp.test", "wrong password 123")
        self.assertEqual(self.login("lock@corp.test").status_code, 429)  # даже верный пароль не пускает во время блокировки

    def test_role_cannot_be_chosen_at_registration(self):
        self.assertEqual(self.register("evil@corp.test", role="support").status_code, 201)
        tok = self.login("evil@corp.test").json["access_token"]
        self.assertEqual(jwt_decode(tok, SECRET, self.settings.jwt_issuer, self.settings.jwt_audience)["role"], "participant")
        self.assertEqual(self.c.get("/support/payments", headers=self.auth(tok)).status_code, 403)

    def test_seeded_support_account_has_support_role(self):
        tok = self.login("support@demo.test", "Support-demo-2026!").json["access_token"]
        self.assertEqual(self.c.get("/support/payments", headers=self.auth(tok)).status_code, 200)

    # ---------- токены и права ----------
    def test_full_flow_with_tokens(self):
        buyer = self.token("buyer@corp.test", "ООО Ромашка")
        r = self.c.post("/orders", headers=self.auth(buyer), json={"edition_id": "conf", "tariff_id": "online", "quantity": 1, "organization": "ООО Ромашка"})
        self.assertEqual(r.status_code, 201)
        me = self.c.get("/auth/me", headers=self.auth(buyer)).json
        self.assertEqual(r.json["buyer_account_id"], me["sub"])
        stranger = self.token("stranger@corp.test")
        self.assertEqual(self.c.get(f"/orders/{r.json['id']}", headers=self.auth(stranger)).status_code, 404)
        # организация берётся из подписанного токена: заголовком её не подделать
        sneaky = {**self.auth(stranger), "X-Organization": "ООО Ромашка", "X-Role": "support", "X-Account-Id": me["sub"]}
        self.assertEqual(self.c.get(f"/orders/{r.json['id']}", headers=sneaky).status_code, 404)
        self.assertEqual(self.c.get("/support/payments", headers=sneaky).status_code, 403)

    def test_requests_without_valid_token_are_rejected(self):
        self.assertEqual(self.c.get("/orders").status_code, 401)
        self.assertEqual(self.c.get("/orders", headers={"X-Account-Id": "x", "X-Role": "support"}).status_code, 401)  # заголовки в режиме jwt не работают
        self.assertEqual(self.c.get("/orders", headers={"Authorization": "Basic YTpi" + "x" * 20}).status_code, 401)
        self.assertEqual(self.c.get("/orders", headers=self.auth("not.a.jwt")).status_code, 401)

    def test_forged_tokens_are_rejected(self):
        good = jwt_encode(self.claims(), SECRET)
        self.assertEqual(self.c.get("/orders", headers=self.auth(good)).status_code, 200)
        head, body, sig = good.split(".")
        import base64
        def b64(d):
            return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
        cases = {
            "изменённые данные": ".".join([head, b64(self.claims(role="support")), sig]),
            "alg none": ".".join([b64({"alg": "none", "typ": "JWT"}), b64(self.claims(role="support")), ""]),
            "чужой секрет": jwt_encode(self.claims(), "another-secret-another-secret-123456"),
            "просрочен": jwt_encode(self.claims(exp=int(time.time()) - 10), SECRET),
            "без срока": jwt_encode({k: v for k, v in self.claims().items() if k != "exp"}, SECRET),
            "чужая аудитория": jwt_encode(self.claims(aud="other-service"), SECRET),
            "чужой издатель": jwt_encode(self.claims(iss="evil"), SECRET),
            "неизвестная роль": jwt_encode(self.claims(role="admin"), SECRET),
        }
        for name, tok in cases.items():
            self.assertEqual(self.c.get("/orders", headers=self.auth(tok)).status_code, 401, name)

    # ---------- подпись webhook ----------
    def webhook(self, payload, signature="auto", ts=None):
        raw = json.dumps(payload).encode()
        h = {"Content-Type": "application/json"}
        if signature == "auto":
            h["X-Signature"] = sign_webhook(WH_SECRET, raw, ts)
        elif signature:
            h["X-Signature"] = signature
        return self.c.post("/payments/webhook", data=raw, headers=h)

    def test_webhook_requires_valid_signature(self):
        msg = {"event_id": "e1", "provider_payment_id": "pay_x", "status": "pending", "amount_minor": 1, "currency": "RUB"}
        self.assertEqual(self.webhook(msg, signature=None).status_code, 401)  # без подписи: бесплатных билетов не будет
        self.assertEqual(self.webhook(msg, signature="t=1,v1=deadbeef").status_code, 401)
        self.assertEqual(self.webhook(msg, ts=int(time.time()) - 3600).status_code, 401)  # старое сообщение не принимается
        raw = json.dumps(msg).encode()
        sig = sign_webhook(WH_SECRET, raw)
        tampered = self.c.post("/payments/webhook", data=raw.replace(b"pending", b"succeed"), headers={"X-Signature": sig, "Content-Type": "application/json"})
        self.assertEqual(tampered.status_code, 401)  # тело изменили после подписи
        self.assertEqual(self.webhook(msg).status_code, 200)

    def test_forged_payment_cannot_create_tickets(self):
        buyer = self.token("buyer@corp.test")
        o = self.c.post("/orders", headers=self.auth(buyer), json={"edition_id": "conf", "tariff_id": "offline", "quantity": 2}).json
        fake = {"event_id": "evil-1", "provider_payment_id": o["payment"]["provider_payment_id"], "status": "succeeded",
                "amount_minor": o["total_minor"], "currency": "RUB"}
        self.assertEqual(self.webhook(fake, signature=None).status_code, 401)
        worker.run_until_idle(self.ctx)
        self.assertEqual(self.c.get(f"/orders/{o['id']}/tickets", headers=self.auth(buyer)).json["tickets"], [])

    def test_internal_endpoint_needs_service_token(self):
        ev = {"event_id": "u1", "type": "TicketUsed", "payload": {"ticket_id": "t1"}}
        self.assertEqual(self.c.post("/internal/events", json=ev).status_code, 403)
        self.assertEqual(self.c.post("/internal/events", json=ev, headers={"X-Service-Token": "svc-token"}).status_code, 202)

    # ---------- «исполняемые команды» и неверные данные ----------
    PAYLOADS = ["'; DROP TABLE orders_orders; --", "' OR '1'='1", "1; SELECT * FROM identity_users", "<script>alert(1)</script>",
                "$(rm -rf /)", "`id`", "{{7*7}}", "../../etc/passwd"]

    def test_injection_strings_are_stored_as_plain_data(self):
        buyer = self.token("buyer@corp.test")
        for payload in self.PAYLOADS:
            r = self.c.post("/orders", headers=self.auth(buyer), json={"edition_id": "conf", "tariff_id": "online", "quantity": 1, "organization": payload})
            self.assertEqual(r.status_code, 201, payload)
            self.assertEqual(r.json["organization"], payload)  # сохранено как обычный текст, ничего не выполнено
        with self.ctx.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM orders_orders").fetchone()[0], len(self.PAYLOADS))  # таблица на месте
        self.assertEqual(len(self.c.get("/orders", headers=self.auth(buyer)).json), len(self.PAYLOADS))

    def test_strict_formats_reject_payloads_in_identifiers_and_contacts(self):
        buyer = self.token("buyer@corp.test")
        h = self.auth(buyer)
        for payload in self.PAYLOADS:
            self.assertEqual(self.c.post("/orders", headers=h, json={"edition_id": payload, "tariff_id": "online", "quantity": 1}).status_code, 422, payload)
            self.assertEqual(self.c.post("/orders", headers=h, json={"edition_id": "conf", "tariff_id": payload, "quantity": 1}).status_code, 422, payload)
        o = self.c.post("/orders", headers=h, json={"edition_id": "conf", "tariff_id": "online", "quantity": 1}).json
        for payload in self.PAYLOADS:
            self.assertEqual(self.c.post(f"/orders/{o['id']}/invitations", headers=h, json={"invitee_contact": payload}).status_code, 422, payload)

    def test_path_parameters_with_injection_do_not_leak(self):
        buyer = self.auth(self.token("buyer@corp.test"))
        for path in ("/orders/1' OR '1'='1", "/orders/%27%3B%20DROP%20TABLE%20orders_orders%3B--", "/tickets/..%2F..%2Fetc%2Fpasswd"):
            self.assertIn(self.c.get(path, headers=buyer).status_code, (404, 422), path)

    def test_bad_input_is_rejected(self):
        h = self.auth(self.token("buyer@corp.test"))
        base = {"edition_id": "conf", "tariff_id": "online", "quantity": 1}
        self.assertEqual(self.c.post("/orders", headers=h, json={**base, "organization": "a\x00b"}).status_code, 422)  # управляющие символы
        self.assertEqual(self.c.post("/orders", headers=h, json={**base, "organization": "x" * 121}).status_code, 422)
        self.assertEqual(self.c.post("/orders", headers=h, json={**base, "organization": ["a"]}).status_code, 422)
        self.assertEqual(self.c.post("/orders", headers=h, json={**base, "quantity": True}).status_code, 422)
        self.assertEqual(self.c.post("/orders", headers=h, json=[1, 2]).status_code, 422)
        self.assertEqual(self.c.post("/orders", headers=h, data="{not json", content_type="application/json").status_code, 422)
        big = self.c.post("/orders", headers=h, json={**base, "organization": "x" * 20000})
        self.assertEqual(big.status_code, 413)
        self.assertEqual(big.content_type, "application/problem+json")

    # ---------- заголовки, лимиты, документация ----------
    def test_security_headers_and_no_internal_details(self):
        r = self.c.get("/orders")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        with mock.patch("ticket_order.orders.list_orders", side_effect=RuntimeError("secret internals /srv/db.sqlite")):
            r = self.c.get("/orders", headers=self.auth(self.token("buyer@corp.test")))
        self.assertEqual(r.status_code, 500)
        self.assertNotIn("secret internals", r.get_data(as_text=True))  # трассировка и пути наружу не уходят

    def test_swagger_and_openapi_are_served(self):
        self.assertIn("swagger-ui", self.c.get("/docs").get_data(as_text=True))
        spec = self.c.get("/openapi.json").json
        self.assertIn("/orders", spec["paths"])
        self.assertIn("bearerAuth", spec["components"]["securitySchemes"])
        self.assertTrue(self.c.get("/openapi.yaml").get_data(as_text=True).startswith("openapi:"))


class RateLimitTests(unittest.TestCase):
    def test_rate_limit_per_account(self):
        ctx, c, st, _ = make(rate_limit_per_minute=5)
        tok = jwt_encode({"sub": "acc-1", "role": "participant", "iss": st.jwt_issuer, "aud": st.jwt_audience, "exp": int(time.time()) + 600}, SECRET)
        h = {"Authorization": "Bearer " + tok}
        codes = [c.get("/orders", headers=h).status_code for _ in range(7)]
        self.assertEqual(codes, [200] * 5 + [429] * 2)
        r = c.get("/orders", headers=h)
        self.assertTrue(int(r.headers["Retry-After"]) >= 1)
        other = jwt_encode({"sub": "acc-2", "role": "participant", "iss": st.jwt_issuer, "aud": st.jwt_audience, "exp": int(time.time()) + 600}, SECRET)
        self.assertEqual(c.get("/orders", headers={"Authorization": "Bearer " + other}).status_code, 200)  # лимит на аккаунт, а не общий


if __name__ == "__main__":
    unittest.main()
