"""Клиенты соседних систем. В демо за ними стоят моки (каталог и платёжный провайдер)."""
import logging
import threading
import time

import requests

from .errors import CatalogUnavailable, NotFound, ProviderUnavailable


class CatalogClient:
    def __init__(self, base_url, timeout=3.0):
        self.base, self.timeout = base_url.rstrip("/"), timeout

    def get_tariff(self, edition_id, tariff_id):
        try:
            r = requests.get(f"{self.base}/editions/{edition_id}/tariffs/{tariff_id}", timeout=self.timeout)
        except requests.RequestException as exc:
            raise CatalogUnavailable(str(exc))
        if r.status_code == 404:
            raise NotFound("tariff not found")
        if r.status_code >= 500:
            raise CatalogUnavailable(f"catalog answered {r.status_code}")
        return r.json()


class PaymentProviderClient:
    def __init__(self, base_url, timeout=3.0):
        self.base, self.timeout = base_url.rstrip("/"), timeout

    def _post(self, path, body, key):
        try:
            r = requests.post(f"{self.base}{path}", json=body, headers={"Idempotency-Key": key}, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ProviderUnavailable(str(exc))
        if r.status_code >= 500:
            raise ProviderUnavailable(f"provider answered {r.status_code}")
        if r.status_code >= 400:
            raise ProviderUnavailable(f"provider rejected: {r.status_code} {r.text[:200]}")
        return r.json()

    def create_payment(self, payment_id, order_id, amount_minor, currency):
        return self._post("/payments", {"order_id": order_id, "amount_minor": amount_minor, "currency": currency}, payment_id)

    def refund(self, refund_id, provider_payment_id, amount_minor):
        return self._post(f"/payments/{provider_payment_id}/refunds", {"refund_id": refund_id, "amount_minor": amount_minor}, refund_id)


log = logging.getLogger("ticket_order.cache")


class CachedCatalog:
    """Кэш тарифов в памяти процесса. Тарифы читаются часто и меняются редко.
    - TTL: свежая запись отдаётся без обращения к Catalog;
    - защита от «давки»: при истечении TTL к Catalog идёт один запрос на ключ, остальные ждут его результат;
    - stale-if-error: если Catalog недоступен, отдаём устаревшую запись не старше stale_ttl.
    Цена в заказе фиксируется из кэша, поэтому изменение тарифа применяется с задержкой до TTL (30 с по умолчанию)."""

    def __init__(self, inner, ttl=30.0, stale_ttl=300.0, clock=time.monotonic):
        self.inner, self.ttl, self.stale_ttl, self.clock = inner, ttl, stale_ttl, clock
        self.items, self.locks, self.guard = {}, {}, threading.Lock()
        self.hits = self.misses = self.stale_served = 0

    def get_tariff(self, edition_id, tariff_id):
        key = (edition_id, tariff_id)
        item = self.items.get(key)
        if item and self.clock() - item[1] < self.ttl:
            self.hits += 1
            return dict(item[0])
        with self.guard:
            lock = self.locks.setdefault(key, threading.Lock())
        with lock:
            item = self.items.get(key)
            if item and self.clock() - item[1] < self.ttl:  # пока ждали, другой поток уже обновил
                self.hits += 1
                return dict(item[0])
            self.misses += 1
            try:
                value = self.inner.get_tariff(edition_id, tariff_id)
            except CatalogUnavailable:
                if item and self.clock() - item[1] < self.stale_ttl:
                    self.stale_served += 1
                    log.warning("catalog unavailable, serving stale tariff %s", key)
                    return dict(item[0])
                raise
            self.items[key] = (value, self.clock())
            return dict(value)
