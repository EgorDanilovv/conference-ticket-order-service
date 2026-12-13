import logging
import threading

from . import orders, ticketing
from .outbox import dispatch_outbox

log = logging.getLogger("ticket_order.worker")


def run_once(ctx):
    """Один проход воркера: сроки, публикация событий, возвраты денег."""
    stats = {"expired_orders": orders.expire_reservations(ctx), "expired_invitations": ticketing.expire_invitations(ctx)}
    stats["events"] = dispatch_outbox(ctx)
    stats["refunds"] = orders.process_refunds(ctx)
    stats["events"] += dispatch_outbox(ctx)
    return stats


def run_until_idle(ctx, max_rounds=20):
    total = {"events": 0, "refunds": 0, "expired_orders": 0, "expired_invitations": 0}
    for _ in range(max_rounds):
        s = run_once(ctx)
        for k in total:
            total[k] += s[k]
        if not any(s.values()):
            break
    return total


class WorkerThread(threading.Thread):
    def __init__(self, ctx):
        super().__init__(daemon=True, name="ticket-order-worker")
        self.ctx, self.stop_event = ctx, threading.Event()

    def run(self):
        while not self.stop_event.is_set():
            try:
                run_once(self.ctx)
            except Exception:
                log.exception("worker cycle failed")
            self.stop_event.wait(self.ctx.settings.worker_interval_seconds)

    def stop(self):
        self.stop_event.set()
