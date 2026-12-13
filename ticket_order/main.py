"""Локальный запуск: python -m ticket_order.main"""
import os

from .wsgi import app

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
