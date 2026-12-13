"""Outbox / Inbox и шина событий.

Событие пишется в outbox в той же транзакции, что и изменение данных. Воркер публикует его
в шину минимум один раз (at-least-once). Потребители дедуплицируют по eventId через inbox."""
import json
import logging
import uuid

from .db import many
from .timeutil import iso

log = logging.getLogger("ticket_order.events")
SCHEMA_VERSION = 1


def emit(conn, now, type_, payload):
    event_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO outbox(event_id,type,payload,created_at) VALUES(?,?,?,?)",
        (event_id, type_, json.dumps(payload, ensure_ascii=False), iso(now)),
    )
    return event_id


def inbox_once(conn, now, consumer, event_id):
    """True, если событие обрабатывается впервые. Вызывать в той же транзакции, что и эффект."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO inbox(consumer,event_id,handled_at) VALUES(?,?,?)",
        (consumer, event_id, iso(now)),
    )
    return cur.rowcount == 1


class LocalBus:
    """Синхронная шина внутри процесса: модули Orders и Ticketing общаются только событиями."""

    def __init__(self):
        self.subs = {}

    def subscribe(self, type_, handler):
        self.subs.setdefault(type_, []).append(handler)

    def publish(self, ctx, envelope):
        for h in self.subs.get(envelope["type"], []) + self.subs.get("*", []):
            h(ctx, envelope)


class RabbitBus:
    """Дублирует события во внешний брокер для Access, Notifications, Analytics.
    Не проверялась в среде разработки без RabbitMQ: включается только при RABBIT_URL."""

    def __init__(self, url, exchange="conference.events"):
        import pika  # импорт здесь, чтобы pika не требовалась для тестов
        self.pika = pika
        self.url, self.exchange = url, exchange
        self.conn = None

    def _channel(self):
        if self.conn is None or self.conn.is_closed:
            self.conn = self.pika.BlockingConnection(self.pika.URLParameters(self.url))
            self.ch = self.conn.channel()
            self.ch.exchange_declare(self.exchange, exchange_type="topic", durable=True)
        return self.ch

    def publish(self, ctx, envelope):
        try:
            self._channel().basic_publish(
                self.exchange, envelope["type"], json.dumps(envelope, ensure_ascii=False).encode(),
                properties=self.pika.BasicProperties(delivery_mode=2, message_id=envelope["event_id"]),
            )
        except Exception:
            self.conn = None
            raise


class CompositeBus:
    def __init__(self, *buses):
        self.buses = list(buses)

    def subscribe(self, type_, handler):
        self.buses[0].subscribe(type_, handler)

    def publish(self, ctx, envelope):
        for b in self.buses:
            b.publish(ctx, envelope)


def envelope(row):
    return {
        "event_id": row["event_id"], "type": row["type"], "schema_version": SCHEMA_VERSION,
        "occurred_at": row["created_at"], "payload": json.loads(row["payload"]),
    }


def dispatch_outbox(ctx, limit=100):
    """Публикует неотправленные события. При сбое обработчика событие остаётся и повторится."""
    with ctx.db.read() as c:
        rows = many(c, "SELECT * FROM outbox WHERE published_at IS NULL ORDER BY id LIMIT ?", (limit,))
    done = 0
    for r in rows:
        env = envelope(r)
        try:
            ctx.bus.publish(ctx, env)
        except Exception as exc:  # обработчик упал: повторим позже, обработчики идемпотентны
            log.warning("event %s %s failed: %s", r["type"], r["event_id"], exc)
            with ctx.db.tx() as c:
                c.execute("UPDATE outbox SET attempts=attempts+1,last_error=? WHERE id=?", (str(exc)[:300], r["id"]))
            continue
        with ctx.db.tx() as c:
            c.execute("UPDATE outbox SET published_at=? WHERE id=?", (iso(ctx.now()), r["id"]))
        log.info("event %s %s", r["type"], json.dumps(env["payload"], ensure_ascii=False))
        done += 1
    return done
