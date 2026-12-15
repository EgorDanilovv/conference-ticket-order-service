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
            self.ch.confirm_delivery()  # брокер подтверждает приём; при переполнении очереди (reject-publish) будет исключение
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


class KafkaBus:
    """Публикация в Kafka (confluent-kafka): ключ партиции = идентификатор агрегата, поэтому события одного заказа
    или билета сохраняют порядок. Идемпотентный продюсер и acks=all. Не проверялась без Kafka: включается при KAFKA_BOOTSTRAP."""

    def __init__(self, bootstrap, topic="conference.events"):
        from confluent_kafka import Producer  # импорт здесь, чтобы библиотека не требовалась для тестов
        self.topic = topic
        self.producer = Producer({"bootstrap.servers": bootstrap, "enable.idempotence": True, "acks": "all",
                                  "delivery.timeout.ms": 10000})

    def publish(self, ctx, envelope):
        errors = []
        key = envelope["payload"].get("order_id") or envelope["payload"].get("ticket_id") or envelope["event_id"]
        self.producer.produce(self.topic, key=str(key), value=json.dumps(envelope, ensure_ascii=False).encode(),
                              headers=[("event_type", envelope["type"].encode())],
                              on_delivery=lambda err, msg: errors.append(err) if err else None)
        self.producer.flush(10)
        if errors:
            raise RuntimeError(f"kafka delivery failed: {errors[0]}")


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


def dispatch_outbox(ctx, limit=None):
    """Публикует пачку неотправленных событий. При сбое обработчика или брокера событие остаётся в outbox
    и повторится; после outbox_max_attempts неудач оно считается «мёртвым» и ждёт ручного разбора."""
    limit = limit or ctx.settings.outbox_batch_size
    with ctx.db.read() as c:
        rows = many(c, "SELECT * FROM outbox WHERE published_at IS NULL AND attempts < ? ORDER BY id LIMIT ?",
                    (ctx.settings.outbox_max_attempts, limit))
    ok, failed = [], []
    for r in rows:
        env = envelope(r)
        try:
            ctx.bus.publish(ctx, env)
        except Exception as exc:  # обработчики идемпотентны, повтор безопасен
            log.warning("event %s %s failed: %s", r["type"], r["event_id"], exc)
            failed.append((str(exc)[:300], r["id"]))
            continue
        ok.append(r["id"])
        log.debug("event %s %s", r["type"], json.dumps(env["payload"], ensure_ascii=False))
    if ok or failed:
        now = iso(ctx.now())
        with ctx.db.tx() as c:
            c.executemany("UPDATE outbox SET published_at=? WHERE id=?", [(now, i) for i in ok])
            c.executemany("UPDATE outbox SET attempts=attempts+1,last_error=? WHERE id=?", failed)
    return len(ok)


def drain_outbox(ctx, max_batches=40):
    """Публикует события пачками, пока они есть (но не бесконечно, чтобы воркер успевал заниматься сроками)."""
    total = 0
    for _ in range(max_batches):
        n = dispatch_outbox(ctx)
        total += n
        if n < ctx.settings.outbox_batch_size:
            break
    return total


def outbox_stats(ctx):
    with ctx.db.read() as c:
        pending = c.execute("SELECT COUNT(*) FROM outbox WHERE published_at IS NULL AND attempts < ?", (ctx.settings.outbox_max_attempts,)).fetchone()[0]
        dead = c.execute("SELECT COUNT(*) FROM outbox WHERE published_at IS NULL AND attempts >= ?", (ctx.settings.outbox_max_attempts,)).fetchone()[0]
    return {"pending": pending, "dead": dead}


def requeue_event(ctx, event_row_id):
    with ctx.db.tx() as c:
        return c.execute("UPDATE outbox SET attempts=0,last_error=NULL WHERE id=? AND published_at IS NULL", (event_row_id,)).rowcount == 1
