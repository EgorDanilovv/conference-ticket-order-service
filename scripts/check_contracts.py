"""Сверяет docs/openapi.yaml с маршрутами Flask и docs/asyncapi.yaml с событиями в коде."""
import os
import re
import sys
import tempfile

import yaml

from ticket_order.api import create_app
from ticket_order.config import Settings
from ticket_order.context import build_context


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = yaml.safe_load(open(os.path.join(root, "docs/openapi.yaml"), encoding="utf-8"))
    d = tempfile.mkdtemp()
    app = create_app(build_context(Settings(db_path=os.path.join(d, "c.db"), identity_db_path=os.path.join(d, "i.db"), demo_mode=True, jwt_secret="x" * 32, webhook_secret="y")))
    routes = {(m, re.sub(r"<(?:\w+:)?(\w+)>", "{id}", r.rule)) for r in app.url_map.iter_rules() for m in r.methods
              if m in ("GET", "POST") and not r.rule.startswith("/static") and r.rule not in ("/docs", "/openapi.json", "/openapi.yaml")}
    doc = {(m.upper(), re.sub(r"\{\w+\}", "{id}", p)) for p, v in spec["paths"].items() for m in v}
    code = "".join(open(os.path.join(root, "ticket_order", f), encoding="utf-8").read() for f in ("orders.py", "ticketing.py"))
    emitted = set(re.findall(r'emit\(\w+, \w+, "(\w+)"', code))
    channels = set(yaml.safe_load(open(os.path.join(root, "docs/asyncapi.yaml"), encoding="utf-8"))["channels"]) - {"TicketUsed"}
    problems = []
    problems += [f"нет в openapi: {r}" for r in sorted(routes - doc)] + [f"нет в коде: {r}" for r in sorted(doc - routes)]
    problems += [f"нет в asyncapi: {e}" for e in sorted(emitted - channels)] + [f"не публикуется: {e}" for e in sorted(channels - emitted)]
    print("\n".join(problems) or "контракты совпадают с кодом")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
