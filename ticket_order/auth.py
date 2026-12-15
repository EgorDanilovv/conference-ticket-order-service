"""Аутентификация и роли.

jwt     : Authorization: Bearer <JWT> от Identity. Подпись, срок, издатель и аудитория проверяются,
          роль и организация берутся ТОЛЬКО из подписанных данных токена.
headers : заглушка X-Account-Id / X-Role для тестов и отладки (небезопасно, в продакшене выключена)."""
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote

from .errors import Forbidden, TooManyRequests, Unauthorized
from .security import InvalidToken, jwt_decode


@dataclass
class Actor:
    account_id: str
    email: str = ""
    role: str = "participant"   # participant | support
    organization: Optional[str] = None

    @property
    def is_support(self):
        return self.role == "support"


def from_headers(h):
    """Режим headers: небезопасная заглушка."""
    account = h.get("X-Account-Id")
    if not account:
        raise Unauthorized("X-Account-Id header is required")
    role = (h.get("X-Role") or "participant").lower()
    if role not in ("participant", "support"):
        raise Unauthorized("unknown role")
    # HTTP-заголовки передают только ASCII, поэтому название организации приходит в URL-кодировке
    org = unquote(h.get("X-Organization") or "") or None
    return Actor(account, unquote(h.get("X-Account-Email") or "").strip().lower(), role, org)


def require_support(actor):
    if not actor.is_support:
        raise Forbidden("support role is required")


def owns_order(actor, order):
    """Покупатель видит заказы свои и своей организации; поддержка видит всё."""
    if actor.is_support or order["buyer_account_id"] == actor.account_id:
        return True
    return bool(actor.organization and order.get("organization") == actor.organization)


def from_request(req, ctx):
    """Определяет, кто вызывает, и проверяет лимит запросов на аккаунт."""
    st = ctx.settings
    if st.auth_mode == "headers":
        actor = from_headers(req.headers)
    else:
        header = req.headers.get("Authorization", "")
        if not header.startswith("Bearer ") or len(header) < 20:
            raise Unauthorized("Bearer token is required")
        try:
            claims = jwt_decode(header[7:].strip(), st.jwt_secret, st.jwt_issuer, st.jwt_audience)
        except InvalidToken as exc:
            raise Unauthorized(f"invalid token: {exc}")
        role = claims.get("role", "participant")
        if role not in ("participant", "support"):
            raise Unauthorized("unknown role in token")
        actor = Actor(claims["sub"], str(claims.get("email", "")).lower(), role, claims.get("org") or None)
    ok, retry = ctx.limiter.allow(actor.account_id)
    if not ok:
        raise TooManyRequests("rate limit exceeded for this account", retry_after=retry)
    return actor
