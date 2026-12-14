"""Запускает всё для демо в одном процессе: мок каталога (8101), мок платёжного провайдера (8102)
и сам сервис (8090) с встроенным воркером. Запуск: python -m scripts.run_local"""
import logging
import os
import tempfile
import threading
import time

from werkzeug.serving import make_server

from mocks import catalog, payment_provider
from ticket_order.api import create_app
from ticket_order.config import Settings
from ticket_order.context import build_context
from ticket_order.worker import WorkerThread

SERVICE_PORT = int(os.environ.get("PORT", "8090"))


def serve(app, port):
    srv = make_server("0.0.0.0", port, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    db_path = os.environ.get("DB_PATH") or os.path.join(tempfile.mkdtemp(), "demo.db")
    serve(catalog.create_app(), 8101)
    serve(payment_provider.create_app(webhook_url=f"http://localhost:{SERVICE_PORT}/payments/webhook"), 8102)
    settings = Settings(db_path=db_path, catalog_url="http://localhost:8101", payment_url="http://localhost:8102",
                        refund_backoff_base_seconds=1, refund_backoff_max_seconds=4, worker_interval_seconds=0.3)
    ctx = build_context(settings)
    WorkerThread(ctx).start()
    serve(create_app(ctx), SERVICE_PORT)
    print("Ticket & Order Service: http://localhost:%d  (db: %s)\nмок каталога: :8101, мок провайдера: :8102. Ctrl+C для остановки" % (SERVICE_PORT, db_path))
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()