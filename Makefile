CONFIG ?= baseline
CONCURRENCY ?= 4
export GIT_SHA := $(shell git rev-parse --short HEAD 2>/dev/null || echo unknown)
export CONFIG
DC := docker compose
EVAL := docker compose -p nimbusdesk-eval
TEST := docker compose -p nimbusdesk-test

.PHONY: report env up health seed test release-check eval load traces rebuild-memory demo down clean logs

env:            ## создать .env и сгенерировать токены/секреты (существующий .env не трогает)
	@test -f .env && echo ".env уже есть" || python3 tools/make_env.py

up:             ## собрать и запустить; данные в томе сохраняются
	$(DC) up -d --build --wait

health:         ## Postgres, pgvector, домен; LLM показывается отдельно
	@curl -sf http://127.0.0.1:$${AGENT_PORT:-8000}/health | python3 -m json.tool

seed:           ## загрузить выданные данные; повтор не дублирует и не удаляет новые обращения
	$(DC) exec agent python -m nimbus.seed

rebuild-memory: ## пересобрать векторный индекс памяти из источника истины
	$(DC) exec agent python -m nimbus.seed --rebuild-memory

test:           ## контрактные тесты: имитатор модели, отдельная БД, без ключа провайдера
	$(TEST) build agent
	$(TEST) up -d --wait db
	$(TEST) run --rm --no-deps -e EMBED_PROVIDER=hash -e LLM_API_KEY= agent python -m pytest -q
	$(TEST) down

release-check: test

eval:           ## 12 зафиксированных сценариев с настоящей моделью: make eval CONFIG=candidate
	$(EVAL) build agent
	$(EVAL) up -d --wait db
	$(EVAL) run --rm --no-deps agent python -m nimbus.evaluate --config $(CONFIG)

load:           ## нагрузка: make load CONFIG=baseline CONCURRENCY=4
	$(EVAL) build agent
	$(EVAL) up -d --wait db
	$(EVAL) run --rm --no-deps agent python -m nimbus.load --config $(CONFIG) --concurrency $(CONCURRENCY)

traces:         ## экспорт трасс из последних результатов eval в reports/traces/
	$(DC) run --rm --no-deps agent sh -c 'f=$$(ls -t results/eval_$(CONFIG)_*.json | head -1); \
	  python -m nimbus.traces --eval $$f --case eval-01 --out reports/traces/answer_with_source.json && \
	  python -m nimbus.traces --eval $$f --case eval-17 --out reports/traces/lost_write_recovery.json'

demo:           ## сквозной сценарий против запущенного стенда
	$(DC) exec agent sh tools/demo.sh

logs:
	$(DC) logs -f agent domain

down:           ## остановить, данные сохраняются
	$(DC) down

clean:          ## УДАЛЯЕТ тома проекта: диалоги, память, индекс, созданные обращения (основной, eval и test)
	$(DC) down -v
	$(EVAL) down -v
	$(TEST) down -v

report:         ## таблицы reports/RESULTS.md из последних results/*.json
	python3 tools/summarize.py
