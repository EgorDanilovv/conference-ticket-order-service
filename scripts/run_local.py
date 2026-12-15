"""Запускает всё для демо в одном процессе: мок каталога (8101), мок платёжного провайдера (8102)
и сам сервис (8000) с встроенным воркером. Запуск: python -m scripts.run_local"""
import logging
import os
import tempfile
import threading
import time

from werkzeug.serving import BaseWSGIServer, make_server

BaseWSGIServer.request_queue_size = 2048  # очередь ожидающих соединений ОС (по умолчанию 128): при пике клиенты ждут, а не получают отказ

from mocks import catalog, payment_provider
from ticket_order.api import create_app
from ticket_order.config import Settings
from ticket_order.context import build_context
from ticket_order.worker import WorkerThread


def serve(app, port):
    srv = make_server("0.0.0.0", port, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    base = os.environ.get("DATA_DIR") or tempfile.mkdtemp()
    db_path = os.environ.get("DB_PATH") or os.path.join(base, "demo.db")
    # демо-секреты: для своего окружения задайте JWT_SECRET, WEBHOOK_SECRET, INTERNAL_TOKEN
    jwt_secret = os.environ.get("JWT_SECRET", "demo-jwt-secret-change-me-0123456789abcdef")
    webhook_secret = os.environ.get("WEBHOOK_SECRET", "demo-webhook-secret-change-me")
    os.environ.setdefault("DEMO_SUPPORT_EMAIL", "support@demo.test")
    os.environ.setdefault("DEMO_SUPPORT_PASSWORD", "Support-demo-2026!")
    serve(catalog.create_app(), 8101)
    serve(payment_provider.create_app(webhook_url="http://localhost:8000/payments/webhook", webhook_secret=webhook_secret), 8102)
    settings = Settings(db_path=db_path, identity_db_path=os.path.join(base, "identity.db"), catalog_url="http://localhost:8101",
                        payment_url="http://localhost:8102", refund_backoff_base_seconds=1, refund_backoff_max_seconds=4,
                        worker_interval_seconds=0.3, auth_mode="jwt", jwt_secret=jwt_secret, webhook_secret=webhook_secret,
                        internal_token=os.environ.get("INTERNAL_TOKEN", "demo-internal-token"), demo_mode=True,
                        rate_limit_per_minute=int(os.environ.get("RATE_LIMIT_PER_MINUTE", "600")),
                        max_inflight=int(os.environ.get("MAX_INFLIGHT", "64")))
    ctx = build_context(settings)
    WorkerThread(ctx).start()
    serve(create_app(ctx), 8000)
    print("Ticket & Order Service: http://localhost:8000   Swagger UI: http://localhost:8000/docs\n"
          "мок каталога: :8101, мок провайдера: :8102, данные: %s\n"
          "демо-поддержка: support@demo.test / Support-demo-2026!   Ctrl+C для остановки" % base)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
