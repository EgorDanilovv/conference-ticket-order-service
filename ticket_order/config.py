import os
from dataclasses import dataclass


@dataclass
class Settings:
    db_path: str = "data/ticket_order.db"
    catalog_url: str = "http://localhost:8101"
    payment_url: str = "http://localhost:8102"
    reservation_ttl_seconds: int = 900          # срок оплаты и резерва, R07
    invitation_ttl_seconds: int = 7 * 24 * 3600  # срок жизни приглашения (допущение)
    refund_backoff_base_seconds: int = 5
    refund_backoff_max_seconds: int = 300
    worker_interval_seconds: float = 1.0
    worker_embedded: bool = True
    rabbit_url: str = ""                          # если задан, события дублируются в RabbitMQ
    http_timeout_seconds: float = 3.0
    max_quantity_per_order: int = 100

    @classmethod
    def from_env(cls):
        e = os.environ
        d = cls()
        return cls(
            db_path=e.get("DB_PATH", d.db_path),
            catalog_url=e.get("CATALOG_URL", d.catalog_url),
            payment_url=e.get("PAYMENT_URL", d.payment_url),
            reservation_ttl_seconds=int(e.get("RESERVATION_TTL_SECONDS", d.reservation_ttl_seconds)),
            invitation_ttl_seconds=int(e.get("INVITATION_TTL_SECONDS", d.invitation_ttl_seconds)),
            refund_backoff_base_seconds=int(e.get("REFUND_BACKOFF_BASE_SECONDS", d.refund_backoff_base_seconds)),
            refund_backoff_max_seconds=int(e.get("REFUND_BACKOFF_MAX_SECONDS", d.refund_backoff_max_seconds)),
            worker_interval_seconds=float(e.get("WORKER_INTERVAL_SECONDS", d.worker_interval_seconds)),
            worker_embedded=e.get("WORKER_EMBEDDED", "1") == "1",
            rabbit_url=e.get("RABBIT_URL", ""),
            http_timeout_seconds=float(e.get("HTTP_TIMEOUT_SECONDS", d.http_timeout_seconds)),
            max_quantity_per_order=int(e.get("MAX_QUANTITY_PER_ORDER", d.max_quantity_per_order)),
        )
