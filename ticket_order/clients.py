"""Клиенты соседних систем. В демо за ними стоят моки (каталог и платёжный провайдер)."""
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
