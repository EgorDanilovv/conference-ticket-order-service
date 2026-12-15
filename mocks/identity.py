"""Мок Identity для демо: регистрация, вход, выдача JWT. Подключается к Swagger сервиса при DEMO_MODE=1.

Это НЕ часть Ticket & Order Service: в продакшене Identity отдельный сервис со своей БД. Здесь он нужен, чтобы
преподаватель мог получить токен прямо в Swagger или Postman.

Пароли:
- хранятся только как хеш scrypt (n=2^14, r=8, p=1) со случайной солью 16 байт, сам пароль не сохраняется и не логируется;
- политика: длина 12-128, не из списка частых паролей, не совпадает с адресом почты;
- вход не раскрывает, существует ли пользователь (одинаковый ответ и одинаковая работа для неизвестного адреса);
- после 5 неверных попыток подряд вход блокируется на 15 минут.
Доступ к хранилищу паролей есть только у этого модуля: сервис заказов читает лишь подписанный токен."""
import base64
import hashlib
import hmac
import os
import sqlite3
import threading
import time
import uuid

from flask import Blueprint, jsonify, request

from ticket_order import validation as v
from ticket_order.errors import AppError, Unprocessable
from ticket_order.security import InvalidToken, jwt_decode, jwt_encode

COMMON = {"password1234", "123456789012", "qwertyuiop12", "administrator", "passwordpassword", "letmein12345",
          "welcome12345", "iloveyou1234", "11111111111111", "abc123abc123", "qwerty123456", "password12345"}
MAX_FAILS, LOCK_SECONDS = 5, 900
_N, _R, _P = 2 ** 14, 8, 1
_DUMMY_SALT = b"\x00" * 16


def check_password_policy(password, email):
    if not isinstance(password, str):
        raise Unprocessable("password: must be a string", field="password")
    if len(password) < 12 or len(password) > 128:
        raise Unprocessable("password: length must be from 12 to 128 characters", field="password")
    if password.lower() in COMMON or password.lower() == email.lower() or password.lower() == email.split("@")[0].lower():
        raise Unprocessable("password: too easy to guess", field="password")


def hash_password(password):
    salt = os.urandom(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt${}${}${}${}${}".format(_N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(h).decode())


def verify_password(password, stored):
    try:
        _, n, r, p, salt, digest = stored.split("$")
        h = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(h, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


class UserStore:
    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path, self.lock = path, threading.Lock()
        with self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS identity_users(id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,"
                      "organization TEXT, role TEXT NOT NULL, failed_attempts INTEGER NOT NULL DEFAULT 0, locked_until REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL)")

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        return c

    def create(self, email, password, organization, role="participant"):
        uid = str(uuid.uuid4())
        with self.lock, self._conn() as c:
            try:
                c.execute("INSERT INTO identity_users(id,email,password_hash,organization,role,created_at) VALUES(?,?,?,?,?,?)",
                          (uid, email, hash_password(password), organization, role, time.time()))
            except sqlite3.IntegrityError:
                return None
        return uid

    def get(self, email):
        with self._conn() as c:
            r = c.execute("SELECT * FROM identity_users WHERE email=?", (email,)).fetchone()
        return dict(r) if r else None

    def record(self, email, ok):
        with self.lock, self._conn() as c:
            if ok:
                c.execute("UPDATE identity_users SET failed_attempts=0,locked_until=0 WHERE email=?", (email,))
            else:
                c.execute("UPDATE identity_users SET failed_attempts=failed_attempts+1 WHERE email=?", (email,))
                c.execute("UPDATE identity_users SET locked_until=?,failed_attempts=0 WHERE email=? AND failed_attempts>=?",
                          (time.time() + LOCK_SECONDS, email, MAX_FAILS))


def _problem(status, title, detail=""):
    resp = jsonify({"type": "about:blank", "title": title, "status": status, "detail": detail})
    resp.status_code = status
    resp.headers["Content-Type"] = "application/problem+json"
    return resp


def create_blueprint(settings):
    bp = Blueprint("identity", __name__, url_prefix="/auth")
    store = UserStore(settings.identity_db_path)
    seed_email, seed_pw = os.environ.get("DEMO_SUPPORT_EMAIL"), os.environ.get("DEMO_SUPPORT_PASSWORD")
    if seed_email and seed_pw and store.get(seed_email.lower()) is None:
        check_password_policy(seed_pw, seed_email)
        store.create(seed_email.lower(), seed_pw, None, "support")

    @bp.errorhandler(AppError)
    def on_error(e):
        return _problem(e.status, e.title, e.detail)

    def body():
        d = request.get_json(silent=True)
        if not isinstance(d, dict):
            raise Unprocessable("JSON object body is required")
        return d

    @bp.post("/register")
    def register():
        d = body()
        email = v.email(d.get("email"), "email")
        org = v.text(d.get("organization"), "organization", 120, required=False)
        check_password_policy(d.get("password"), email)
        uid = store.create(email, d["password"], org, "participant")  # роль support самому себе назначить нельзя
        if uid is None:
            return _problem(409, "Conflict", "email is already registered")
        return jsonify({"account_id": uid, "email": email, "organization": org, "role": "participant"}), 201

    @bp.post("/login")
    def login():
        d = body()
        email = v.email(d.get("email"), "email")
        password = d.get("password")
        user = store.get(email)
        if not isinstance(password, str) or len(password) > 128:
            return _problem(401, "Unauthorized", "invalid email or password")
        if user and user["locked_until"] > time.time():
            return _problem(429, "Too many requests", "account is temporarily locked after repeated failures")
        stored = user["password_hash"] if user else None
        if stored is None:  # та же работа для неизвестного адреса, чтобы по времени нельзя было определить, есть ли он
            hashlib.scrypt(password.encode(), salt=_DUMMY_SALT, n=_N, r=_R, p=_P, dklen=32)
            ok = False
        else:
            ok = verify_password(password, stored)
        if user:
            store.record(email, ok)
        if not ok:
            return _problem(401, "Unauthorized", "invalid email or password")
        now = int(time.time())
        claims = {"sub": user["id"], "email": user["email"], "role": user["role"], "org": user["organization"],
                  "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "iat": now, "exp": now + settings.jwt_ttl_seconds}
        return jsonify({"access_token": jwt_encode(claims, settings.jwt_secret), "token_type": "Bearer", "expires_in": settings.jwt_ttl_seconds})

    @bp.get("/me")
    def me():
        header = request.headers.get("Authorization", "")
        try:
            claims = jwt_decode(header[7:].strip(), settings.jwt_secret, settings.jwt_issuer, settings.jwt_audience)
        except InvalidToken as exc:
            return _problem(401, "Unauthorized", str(exc))
        return jsonify({k: claims.get(k) for k in ("sub", "email", "role", "org", "exp")})

    return bp
