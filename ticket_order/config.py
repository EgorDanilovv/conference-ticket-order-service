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
    # безопасность
    auth_mode: str = "jwt"                        # jwt | headers (заголовки только для тестов и отладки)
    jwt_secret: str = ""
    jwt_issuer: str = "conference-identity"
    jwt_audience: str = "ticket-order"
    jwt_ttl_seconds: int = 3600
    webhook_secret: str = ""
    webhook_verify: bool = True
    webhook_tolerance_seconds: int = 300
    internal_token: str = ""
    demo_mode: bool = False                       # демо-эндпоинты и мок Identity в Swagger
    identity_db_path: str = "data/identity.db"
    max_body_bytes: int = 16384
    # нагрузка и отказоустойчивость
    max_inflight: int = 64                        # одновременно обрабатываемых запросов
    inflight_wait_seconds: float = 5.0            # сколько запрос ждёт очередь, потом 503
    rate_limit_per_minute: int = 600              # на один аккаунт, 0 = выключено
    outbox_backlog_limit: int = 50000             # при большем хвосте событий новые заказы получают 503
    outbox_max_attempts: int = 10                 # после этого событие считается «мёртвым»
    outbox_batch_size: int = 500
    catalog_cache_ttl_seconds: float = 30.0
    catalog_stale_ttl_seconds: float = 300.0
    kafka_bootstrap: str = ""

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
            auth_mode=e.get("AUTH_MODE", d.auth_mode),
            jwt_secret=e.get("JWT_SECRET", ""),
            jwt_issuer=e.get("JWT_ISSUER", d.jwt_issuer),
            jwt_audience=e.get("JWT_AUDIENCE", d.jwt_audience),
            jwt_ttl_seconds=int(e.get("JWT_TTL_SECONDS", d.jwt_ttl_seconds)),
            webhook_secret=e.get("WEBHOOK_SECRET", ""),
            webhook_verify=e.get("WEBHOOK_VERIFY", "1") == "1",
            internal_token=e.get("INTERNAL_TOKEN", ""),
            demo_mode=e.get("DEMO_MODE", "0") == "1",
            identity_db_path=e.get("IDENTITY_DB_PATH", d.identity_db_path),
            max_body_bytes=int(e.get("MAX_BODY_BYTES", d.max_body_bytes)),
            max_inflight=int(e.get("MAX_INFLIGHT", d.max_inflight)),
            inflight_wait_seconds=float(e.get("INFLIGHT_WAIT_SECONDS", d.inflight_wait_seconds)),
            rate_limit_per_minute=int(e.get("RATE_LIMIT_PER_MINUTE", d.rate_limit_per_minute)),
            outbox_backlog_limit=int(e.get("OUTBOX_BACKLOG_LIMIT", d.outbox_backlog_limit)),
            outbox_max_attempts=int(e.get("OUTBOX_MAX_ATTEMPTS", d.outbox_max_attempts)),
            outbox_batch_size=int(e.get("OUTBOX_BATCH_SIZE", d.outbox_batch_size)),
            catalog_cache_ttl_seconds=float(e.get("CATALOG_CACHE_TTL_SECONDS", d.catalog_cache_ttl_seconds)),
            catalog_stale_ttl_seconds=float(e.get("CATALOG_STALE_TTL_SECONDS", d.catalog_stale_ttl_seconds)),
            kafka_bootstrap=e.get("KAFKA_BOOTSTRAP", ""),
        )
