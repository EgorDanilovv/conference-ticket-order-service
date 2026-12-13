import logging

from .api import create_app
from .context import build_context
from .worker import WorkerThread

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
ctx = build_context()
app = create_app(ctx)
if ctx.settings.worker_embedded:
    WorkerThread(ctx).start()
