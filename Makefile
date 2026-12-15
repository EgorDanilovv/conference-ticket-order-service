.PHONY: run demo test up down contracts loadtest postman
run:        ## всё в одном процессе без Docker: сервис :8000 (Swagger на /docs), моки :8101 и :8102
	python -m scripts.run_local
demo:       ## сценарий демо против запущенного сервиса
	python -m scripts.demo
test:       ## все проверки (без внешних зависимостей)
	python -m unittest discover -s tests -t . -v
contracts:  ## сверка docs/openapi.yaml и docs/asyncapi.yaml с кодом
	python -m scripts.check_contracts
loadtest:   ## 10000 пользователей; сервис запускать так: OFFLINE_LIMIT=1000 python -m scripts.run_local
	python -m scripts.loadtest --users 10000 --concurrency 200 --quota 1000
postman:    ## пересобрать docs/postman_collection.json
	python -m scripts.make_postman
up:
	docker compose up --build
down:
	docker compose down -v
