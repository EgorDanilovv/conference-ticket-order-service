"""Безопасность: JWT (HS256), подпись webhook, ограничители нагрузки. Только стандартная библиотека."""
import base64
import binascii
import hashlib
import hmac
import json
import threading
import time
from collections import deque


class InvalidToken(Exception):
    pass


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwt_encode(claims: dict, secret: str) -> str:
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode())
    sig = _b64(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def jwt_decode(token: str, secret: str, issuer: str, audience: str, now=None) -> dict:
    """Проверяет алгоритм, подпись, срок жизни, издателя и аудиторию. Алгоритм `none` и чужие алгоритмы отклоняются."""
    try:
        head_s, body_s, sig = token.split(".")
        header = json.loads(_unb64(head_s))
        claims = json.loads(_unb64(body_s))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise InvalidToken("malformed token")
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise InvalidToken("malformed token")
    if header.get("alg") != "HS256":
        raise InvalidToken("unsupported algorithm")
    expected = _b64(hmac.new(secret.encode(), f"{head_s}.{body_s}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, sig):
        raise InvalidToken("bad signature")
    now = time.time() if now is None else now
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise InvalidToken("exp is required")
    if now >= exp:
        raise InvalidToken("token expired")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and now + 30 < nbf:
        raise InvalidToken("token is not valid yet")
    if claims.get("iss") != issuer:
        raise InvalidToken("wrong issuer")
    aud = claims.get("aud")
    if aud != audience and not (isinstance(aud, list) and audience in aud):
        raise InvalidToken("wrong audience")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise InvalidToken("sub is required")
    return claims


def sign_webhook(secret: str, body: bytes, ts=None) -> str:
    ts = int(time.time() if ts is None else ts)
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def verify_webhook(secret: str, header: str, body: bytes, now=None, tolerance=300) -> bool:
    try:
        parts = dict(p.split("=", 1) for p in (header or "").split(","))
        ts, given = int(parts["t"]), parts["v1"]
    except (ValueError, KeyError):
        return False
    now = time.time() if now is None else now
    if abs(now - ts) > tolerance:
        return False  # защита от повторной отправки перехваченного сообщения
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, given)


class RateLimiter:
    """Скользящее окно в памяти процесса: не более `limit` запросов в минуту на ключ."""

    def __init__(self, limit_per_minute, window=60.0, clock=time.monotonic):
        self.limit, self.window, self.clock = limit_per_minute, window, clock
        self.hits, self.lock = {}, threading.Lock()

    def allow(self, key):
        """(разрешено, через сколько секунд повторить)"""
        if self.limit <= 0:
            return True, 0
        now = self.clock()
        with self.lock:
            q = self.hits.setdefault(key, deque())
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False, max(1, int(self.window - (now - q[0])) + 1)
            q.append(now)
            if len(self.hits) > 50000:  # не даём словарю расти бесконечно
                for k in [k for k, v in self.hits.items() if not v or now - v[-1] >= self.window][:10000]:
                    self.hits.pop(k, None)
            return True, 0


class InflightLimiter:
    """Ограничивает число одновременно обрабатываемых запросов; лишние ждут в очереди и по таймауту получают 503."""

    def __init__(self, limit):
        self.sem = threading.BoundedSemaphore(limit) if limit > 0 else None

    def acquire(self, timeout):
        return True if self.sem is None else self.sem.acquire(timeout=timeout)

    def release(self):
        if self.sem is not None:
            self.sem.release()
