.PHONY: run demo test up down contracts
run:        ## всё в одном процессе без Docker: сервис :8000, мок каталога :8101, мок провайдера :8102
	python -m scripts.run_local
demo:       ## сценарий демо против запущенного сервиса
	python -m scripts.demo
test:       ## все проверки (без внешних зависимостей)
	python -m unittest discover -s tests -t . -v
contracts:  ## сверка docs/openapi.yaml и docs/asyncapi.yaml с кодом
	python -m scripts.check_contracts
up:
	docker compose up --build
down:
	docker compose down -v
