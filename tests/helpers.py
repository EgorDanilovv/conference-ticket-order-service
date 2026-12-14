import os
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone

from ticket_order import worker
from ticket_order.api import create_app
from ticket_order.auth import Actor
from ticket_order.config import Settings
from ticket_order.context import build_context
from ticket_order.errors import CatalogUnavailable, NotFound, ProviderUnavailable


class FakeClock:
    def __init__(self):
        self.t = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


class FakeCatalog:
    def __init__(self, offline_limit=5):
        self.available = True
        self.tariffs = {
            ("conf", "online"): {"kind": "online", "price_minor": 300000, "currency": "RUB"},
            ("conf", "offline"): {"kind": "offline", "price_minor": 800000, "currency": "RUB", "offline_limit": offline_limit},
        }

    def get_tariff(self, edition_id, tariff_id):
        if not self.available:
            raise CatalogUnavailable("down")
        t = self.tariffs.get((edition_id, tariff_id))
        if not t:
            raise NotFound("tariff not found")
        return dict(t)


class FakeProvider:
    def __init__(self):
        self.available = True
        self.payments, self.by_key, self.refunds = {}, {}, {}

    def create_payment(self, payment_id, order_id, amount_minor, currency):
        if not self.available:
            raise ProviderUnavailable("down")
        if payment_id in self.by_key:
            return self.payments[self.by_key[payment_id]]
        pid = "pay_" + uuid.uuid4().hex[:8]
        self.payments[pid] = {"provider_payment_id": pid, "pay_url": "https://pay/" + pid, "amount_minor": amount_minor, "currency": currency}
        self.by_key[payment_id] = pid
        return self.payments[pid]

    def refund(self, refund_id, provider_payment_id, amount_minor):
        if not self.available:
            raise ProviderUnavailable("down")
        self.refunds.setdefault(refund_id, {"payment": provider_payment_id, "amount": amount_minor})
        return {"status": "succeeded"}


def make_env(offline_limit=5, **settings):
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    clock, catalog, provider = FakeClock(), FakeCatalog(offline_limit), FakeProvider()
    s = Settings(db_path=path, worker_embedded=False, **settings)
    ctx = build_context(s, catalog=catalog, provider=provider, clock=clock)
    return ctx, clock, catalog, provider


BUYER = Actor("buyer-1", "buyer@corp.test", "participant", "ООО Ромашка")
OUTSIDER = Actor("stranger", "stranger@x.test")
SUPPORT = Actor("support-1", "", "support")


def employee(n):
    return Actor(f"emp-{n}", f"emp{n}@corp.test")


def webhook(provider_payment_id, status="succeeded", amount=None, event_id=None, currency="RUB"):
    return {"event_id": event_id or str(uuid.uuid4()), "provider_payment_id": provider_payment_id, "status": status,
            "amount_minor": amount, "currency": currency}


def paid_order(ctx, quantity=2, tariff="offline", actor=BUYER, organization="ООО Ромашка"):
    """Оформляет и оплачивает заказ, прогоняет воркер: билеты выпущены."""
    from ticket_order import orders
    o = orders.place_order(ctx, actor, "conf", tariff, quantity, organization)
    pid = o["payment"]["provider_payment_id"]
    orders.handle_webhook(ctx, webhook(pid, amount=o["total_minor"]))
    worker.run_until_idle(ctx)
    return orders.get_order(ctx, o["id"], actor)


def run_parallel(fns):
    """Запускает функции одновременно (барьер) и возвращает [("ok", результат) | ("err", исключение)]."""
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