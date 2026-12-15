import logging
import secrets
import time

from .clients import CachedCatalog, CatalogClient, PaymentProviderClient
from .config import Settings
from .db import Database
from .errors import ServiceUnavailable
from .outbox import CompositeBus, KafkaBus, LocalBus, RabbitBus
from .security import InflightLimiter, RateLimiter
from .timeutil import utcnow

log = logging.getLogger("ticket_order")


class Context:
    def __init__(self, settings, db, catalog, provider, bus, clock=utcnow):
        self.settings, self.db, self.catalog, self.provider, self.bus = settings, db, catalog, provider, bus
        self.now = clock
        self.limiter = RateLimiter(settings.rate_limit_per_minute)
        self.inflight = InflightLimiter(settings.max_inflight)
        self._backlog = (0.0, 0)

    def outbox_backlog(self):
        """Число неопубликованных событий; значение кэшируется на секунду, чтобы не считать на каждый запрос."""
        ts, value = self._backlog
        if time.monotonic() - ts > 1.0:
            with self.db.read() as c:
                value = c.execute("SELECT COUNT(*) FROM outbox WHERE published_at IS NULL").fetchone()[0]
            self._backlog = (time.monotonic(), value)
        return value

    def check_backlog(self):
        """Защита от переполнения: если события не успевают уходить, новые заказы не принимаем (503 + Retry-After)."""
        if self.outbox_backlog() > self.settings.outbox_backlog_limit:
            raise ServiceUnavailable("event backlog is too large, retry later", retry_after=5)


def build_context(settings=None, catalog=None, provider=None, clock=utcnow):
    from . import orders, ticketing
    settings = settings or Settings.from_env()
    if settings.auth_mode == "jwt" and not settings.jwt_secret:
        settings.jwt_secret = secrets.token_hex(32)
        log.warning("JWT_SECRET is not set: a random secret was generated, tokens from an external Identity will be rejected")
    if settings.webhook_verify and not settings.webhook_secret:
        settings.webhook_secret = secrets.token_hex(32)
        log.warning("WEBHOOK_SECRET is not set: a random secret was generated, provider webhooks will be rejected")
    db = Database(settings.db_path)
    if catalog is None:
        catalog = CatalogClient(settings.catalog_url, settings.http_timeout_seconds)
        if settings.catalog_cache_ttl_seconds > 0:
            catalog = CachedCatalog(catalog, settings.catalog_cache_ttl_seconds, settings.catalog_stale_ttl_seconds)
    provider = provider or PaymentProviderClient(settings.payment_url, settings.http_timeout_seconds)
    local = LocalBus()
    buses = [local]
    if settings.rabbit_url:
        buses.append(RabbitBus(settings.rabbit_url))
    if settings.kafka_bootstrap:
        buses.append(KafkaBus(settings.kafka_bootstrap))
    ctx = Context(settings, db, catalog, provider, CompositeBus(*buses), clock)
    orders.register(local)
    ticketing.register(local)
    return ctx
