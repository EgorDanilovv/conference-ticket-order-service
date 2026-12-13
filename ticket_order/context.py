from .clients import CatalogClient, PaymentProviderClient
from .config import Settings
from .db import Database
from .outbox import CompositeBus, LocalBus, RabbitBus
from .timeutil import utcnow


class Context:
    def __init__(self, settings, db, catalog, provider, bus, clock=utcnow):
        self.settings, self.db, self.catalog, self.provider, self.bus = settings, db, catalog, provider, bus
        self.now = clock


def build_context(settings=None, catalog=None, provider=None, clock=utcnow):
    from . import orders, ticketing
    settings = settings or Settings.from_env()
    db = Database(settings.db_path)
    catalog = catalog or CatalogClient(settings.catalog_url, settings.http_timeout_seconds)
    provider = provider or PaymentProviderClient(settings.payment_url, settings.http_timeout_seconds)
    local = LocalBus()
    bus = CompositeBus(local, RabbitBus(settings.rabbit_url)) if settings.rabbit_url else CompositeBus(local)
    ctx = Context(settings, db, catalog, provider, bus, clock)
    orders.register(local)
    ticketing.register(local)
    return ctx
