"""Swagger UI для docs/openapi.yaml. Запуск: python -m scripts.swagger_ui  →  http://localhost:8080

Страница Swagger UI подгружается с CDN (нужен интернет), спецификация читается из docs/openapi.yaml при каждом
открытии, поэтому правки файла видны после обновления страницы. Запросы «Try it out» идут через встроенный прокси
/api → сервис (по умолчанию http://localhost:8000, меняется переменной SERVICE_URL), так что настраивать CORS
в самом сервисе не нужно.
"""
import os

import requests
import yaml
from flask import Flask, Response, request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC_PATH = os.path.join(ROOT, "docs", "openapi.yaml")
SERVICE = os.environ.get("SERVICE_URL", "http://localhost:8090").rstrip("/")
PORT = int(os.environ.get("PORT", "8081"))

PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>Ticket &amp; Order Service API</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14/swagger-ui.css"></head>
<body><div id="ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14/swagger-ui-bundle.js"></script>
<script>
SwaggerUIBundle({url: "/openapi.yaml", dom_id: "#ui", deepLinking: true, persistAuthorization: true,
                 tryItOutEnabled: true, displayRequestDuration: true, docExpansion: "list"});
</script></body></html>"""

app = Flask(__name__)


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


@app.get("/openapi.yaml")
def spec():
    data = yaml.safe_load(open(SPEC_PATH, encoding="utf-8"))
    data["servers"] = [{"url": "/api", "description": f"через прокси на {SERVICE}"}]
    return Response(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), mimetype="application/yaml")


@app.route("/api/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def proxy(path):
    headers = {k: v for k, v in request.headers if k.lower() not in ("host", "content-length", "connection")}
    try:
        r = requests.request(request.method, f"{SERVICE}/{path}", params=request.args, data=request.get_data(),
                             headers=headers, timeout=10, allow_redirects=False)
    except requests.RequestException as exc:
        return Response(f'{{"title": "Service unreachable", "status": 502, "detail": "{SERVICE}: {exc}"}}', 502,
                        mimetype="application/problem+json")
    out = Response(r.content, r.status_code)
    for h in ("Content-Type", "Idempotent-Replay"):
        if h in r.headers:
            out.headers[h] = r.headers[h]
    return out


if __name__ == "__main__":
    print(f"Swagger UI: http://localhost:{PORT}   (API: {SERVICE})")
    app.run(host="0.0.0.0", port=PORT)
