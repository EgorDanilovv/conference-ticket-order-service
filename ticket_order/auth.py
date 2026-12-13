"""Заглушка Identity: аккаунт приходит в заголовках. В реальной системе здесь проверка JWT."""
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote

from .errors import Forbidden, Unauthorized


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
