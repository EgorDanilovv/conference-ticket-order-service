"""Мок Catalog: тарифы, цены и квота офлайн-мест. Запуск: python -m mocks.catalog (порт 8101)."""
import os

from flask import Flask, jsonify, request


def create_app(offline_limit=None):
    app = Flask(__name__)
    limit = int(offline_limit if offline_limit is not None else os.environ.get("OFFLINE_LIMIT", "10"))
    state = {"available": True, "tariffs": {
        ("conf-2026", "online"): {"name": "Онлайн", "kind": "online", "price_minor": 300000, "currency": "RUB",
                                  "rights": ["live", "recordings"], "recordings_days": 90},
        ("conf-2026", "offline"): {"name": "Офлайн", "kind": "offline", "price_minor": 800000, "currency": "RUB",
                                   "offline_limit": limit, "rights": ["venue", "live", "recordings"], "recordings_days": 180},
    }}

    @app.get("/editions/<edition_id>/tariffs/<tariff_id>")
    def tariff(edition_id, tariff_id):
        if not state["available"]:
            return jsonify({"error": "unavailable"}), 503
        t = state["tariffs"].get((edition_id, tariff_id))
        if not t:
            return jsonify({"error": "not found"}), 404
        return jsonify({"edition_id": edition_id, "tariff_id": tariff_id, **t})

    @app.post("/admin/availability")
    def availability():
        state["available"] = bool((request.get_json(silent=True) or {}).get("available", True))
        return jsonify({"available": state["available"]})

    @app.post("/admin/offline-limit")
    def set_limit():
        state["tariffs"][("conf-2026", "offline")]["offline_limit"] = int((request.get_json(silent=True) or {})["limit"])
        return jsonify({"limit": state["tariffs"][("conf-2026", "offline")]["offline_limit"]})

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", "8101")))
