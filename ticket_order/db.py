"""Хранилище. Для демо SQLite (WAL, BEGIN IMMEDIATE). Таблицы с префиксами orders_ и ticketing_
соответствуют схемам orders и ticketing из C4 Level 2; в PostgreSQL это отдельные схемы."""
import os
import sqlite3
import threading
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders_orders(
  id TEXT PRIMARY KEY, buyer_account_id TEXT NOT NULL, organization TEXT,
  edition_id TEXT NOT NULL, tariff_id TEXT NOT NULL, kind TEXT NOT NULL,
  quantity INTEGER NOT NULL, unit_price_minor INTEGER NOT NULL, total_minor INTEGER NOT NULL,
  currency TEXT NOT NULL, status TEXT NOT NULL, quota_key TEXT, invoice_number TEXT,
  pay_before TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders_payments(
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL, provider_payment_id TEXT UNIQUE,
  amount_minor INTEGER NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL,
  review_reason TEXT, pay_url TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders_quota(
  key TEXT PRIMARY KEY, limit_total INTEGER NOT NULL, reserved INTEGER NOT NULL DEFAULT 0,
  sold INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS orders_webhooks(
  event_id TEXT PRIMARY KEY, received_at TEXT NOT NULL, result TEXT);
CREATE TABLE IF NOT EXISTS orders_refunds(
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL, payment_id TEXT NOT NULL, ticket_id TEXT,
  amount_minor INTEGER NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL, last_error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency_keys(
  key TEXT NOT NULL, account_id TEXT NOT NULL, request_hash TEXT NOT NULL,
  status_code INTEGER NOT NULL, response_json TEXT NOT NULL, PRIMARY KEY(key, account_id));
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL, action TEXT NOT NULL,
  entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, old_value TEXT, new_value TEXT,
  reason TEXT, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, type TEXT NOT NULL,
  payload TEXT NOT NULL, created_at TEXT NOT NULL, published_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT);
CREATE TABLE IF NOT EXISTS inbox(
  consumer TEXT NOT NULL, event_id TEXT NOT NULL, handled_at TEXT NOT NULL,
  PRIMARY KEY(consumer, event_id));
CREATE TABLE IF NOT EXISTS ticketing_tickets(
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL, edition_id TEXT NOT NULL, tariff_id TEXT NOT NULL,
  kind TEXT NOT NULL, price_minor INTEGER NOT NULL, currency TEXT NOT NULL,
  buyer_account_id TEXT NOT NULL, organization TEXT, owner_account_id TEXT,
  status TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, used_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_tickets_order ON ticketing_tickets(order_id, status);
CREATE INDEX IF NOT EXISTS ix_tickets_owner ON ticketing_tickets(owner_account_id);
CREATE TABLE IF NOT EXISTS ticketing_invitations(
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL, ticket_id TEXT, invitee_contact TEXT NOT NULL,
  created_by TEXT NOT NULL, status TEXT NOT NULL, expires_at TEXT NOT NULL,
  accepted_by TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticketing_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT NOT NULL, action TEXT NOT NULL,
  actor TEXT, reason TEXT, old_value TEXT, new_value TEXT, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticketing_refund_cases(
  id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, order_id TEXT NOT NULL, requested_by TEXT NOT NULL,
  reason TEXT, status TEXT NOT NULL, amount_minor INTEGER NOT NULL, currency TEXT NOT NULL,
  decided_by TEXT, decision_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders_reservations(
  order_id TEXT PRIMARY KEY, quota_key TEXT, quantity INTEGER NOT NULL, status TEXT NOT NULL,
  expires_at TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_outbox_pending ON outbox(id) WHERE published_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_refund_active ON ticketing_refund_cases(ticket_id)
  WHERE status IN ('REQUESTED','APPROVED','EXECUTED');
"""


class Database:
    def __init__(self, path):
        self.path = path
        self._wlock = threading.Lock()  # писатели внутри процесса идут по очереди, без опроса блокировки SQLite
        if path != ":memory:":
            d = os.path.dirname(os.path.abspath(path))
            os.makedirs(d, exist_ok=True)
        with self._connect() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def tx(self):
        """Транзакция записи. BEGIN IMMEDIATE сериализует писателей (в PostgreSQL: SELECT ... FOR UPDATE)."""
        with self._wlock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()

    @contextmanager
    def read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()


def one(conn, sql, args=()):
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else None


def many(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]
