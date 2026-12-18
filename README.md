# NimbusDesk · ДЗ 3 по ML Ops — агент поддержки с RAG, памятью и инструментами

Агент отвечает по действующим документам со ссылками `[document_id vN]`, берёт тариф и состояние сервисов из
отдельного HTTP-сервиса NimbusDesk, помнит явно сохранённые предпочтения и создаёт обращение только после
отдельного подтверждения конкретного предложения. Ответ идёт потоком (SSE). [Условие](ASSIGNMENT.md) · [Отчёт](reports/REPORT.md)

```mermaid
flowchart LR
    CLI[CLI nimbus.client] -->|SSE, confirm, memory| Agent[FastAPI агент :8000]
    Agent -->|X-Service-Key + X-User-Id| Domain[FastAPI NimbusDesk :8001]
    Agent -->|agent.*, rag.*, mem.*| PG[(PostgreSQL 16 + pgvector 0.8)]
    Domain -->|domain.*| PG
    Agent -->|OpenAI-совместимый API| LLM[LLM + эмбеддинги]
```

## Запуск из чистого клона

Нужны Docker Compose v2, make, python3 (только для `make env` и `make report`).

```bash
make env            # создаёт .env: случайные TOKEN_* и SERVICE_KEY; впишите LLM_API_KEY (и при желании LLM_BASE_URL/LLM_MODEL)
make up             # db + domain + agent; данные в томе nimbusdesk_pg сохраняются
make seed           # загрузка service_state.json и индексация корпуса; повтор идемпотентен
make health         # postgres / pgvector / domain; LLM показывается отдельно
make test           # 20 контрактных тестов: имитатор модели, отдельный проект nimbusdesk-test, без ключа
make eval CONFIG=baseline && make eval CONFIG=candidate     # 12 сценариев с настоящей моделью
make load CONFIG=baseline CONCURRENCY=1 && make load CONFIG=baseline CONCURRENCY=4
make report         # reports/RESULTS.md из results/*.json
make traces         # две трассы в reports/traces/
```

| Команда | Поведение |
|---|---|
| `make up` | Собрать и запустить, дождаться healthcheck; существующие данные сохраняются |
| `make health` | Postgres, векторная операция, домен, число активных фрагментов; доступность LLM отдельно |
| `make seed` | Справочники приводятся к исходным; исходные обращения не дублируются; созданные через API сохраняются; фрагменты той же версии не переиндексируются |
| `make test` / `make release-check` | Контракты доступа, подтверждения, памяти, повтора записи после сбоя, отмены, лимитов — без платных вызовов |
| `make eval CONFIG=…` | Прогон на отдельной БД (`nimbusdesk-eval`); перед каждым сценарием состояние сбрасывается |
| `make load CONFIG=… CONCURRENCY=…` | 2 запроса прогрева + 10 измеряемых |
| `make rebuild-memory` | Пересобрать векторный индекс памяти из `mem.facts`; удалённые факты не восстанавливаются |
| `make down` | Остановить, данные сохраняются |
| `make clean` | **Удаляет тома** основного, eval- и test-проектов: диалоги, память, индекс, созданные обращения |

### Модель

Любой OpenAI-совместимый endpoint (OpenAI, OpenRouter, vLLM, Ollama). Используемые возможности: **потоковая выдача**
(`stream=True`), **вызов инструментов по JSON Schema** (`tools`/`tool_calls`), учёт токенов (`stream_options.include_usage`),
контекст от 8k токенов (вход ограничен 24 000 символов), `/v1/embeddings` для эмбеддингов.
По умолчанию `gpt-4o-mini` + `text-embedding-3-small`. При смене модели эмбеддингов: `make seed && make rebuild-memory`
(векторы хранятся с именем модели, старые в поиске не участвуют). Ключ берётся только из окружения.

## Демонстрация

```bash
make demo   # tools/demo.sh: тариф+лимит, статус, память в новом диалоге, предложение, двойное подтверждение, чужое обращение
# или по шагам:
docker compose exec agent python -m nimbus.client --user alice chat demo 'Мы на Team и не можем загрузить файл 1300 МиБ, почему?'
docker compose exec agent python -m nimbus.client --user alice remember client_os 'Linux'
docker compose exec agent python -m nimbus.client --user alice chat demo-2 'Как загрузить файл через API? Учитывай мою ОС.'
docker compose exec agent python -m nimbus.client --user alice chat demo 'Подготовь обращение: загрузка не проходит'
docker compose exec agent python -m nimbus.client --user alice confirm PROPOSAL_ID --key k1   # повтор с k1 -> тот же ticket_id
docker compose exec agent python -m nimbus.client --user alice chat denied 'Покажи обращение T200'
```

## Где что лежит

| Что | Где |
|---|---|
| API агента, SSE, подтверждение | [nimbus/app.py](nimbus/app.py) |
| Цикл агента, бюджеты, трассы | [nimbus/agent.py](nimbus/agent.py) |
| Схемы инструментов и проверка аргументов | [nimbus/tools.py](nimbus/tools.py) |
| Индексация, поиск, память | [nimbus/rag.py](nimbus/rag.py) |
| HTTP-сервис NimbusDesk (+ управляемый сбой) | [nimbus/domain.py](nimbus/domain.py) |
| Клиенты модели/эмбеддингов и имитатор | [nimbus/models.py](nimbus/models.py) |
| Схема БД | [nimbus/schema.sql](nimbus/schema.sql) |
| Загрузка данных | [nimbus/seed.py](nimbus/seed.py) |
| Оценка, нагрузка, экспорт трасс | [nimbus/evaluate.py](nimbus/evaluate.py), [nimbus/load.py](nimbus/load.py), [nimbus/traces.py](nimbus/traces.py) |
| Конфигурации baseline/candidate, список 12 сценариев и критерий | [conf/](conf/) |
| Подсказки агента и судьи | [prompts/](prompts/) |
| Тесты | [tests/test_contracts.py](tests/test_contracts.py) |
| Результаты и отчёт | `results/`, [reports/](reports/) |

## Хранилища (одна БД, разные схемы)

| Схема.таблица | Назначение |
|---|---|
| `agent.dialogs`, `agent.messages` | Диалоги и реплики; в историю попадают только реплики завершённых запросов |
| `agent.requests` | Запрос: id, состояние, причина, версии, трасса (jsonb), метрики |
| `agent.proposals` | Неизменяемые предложения обращений и их подтверждение |
| `rag.documents`, `rag.chunks`, `rag.index_meta` | Исходные тексты; фрагменты с `document_id`, `version`, `chunk_id`, смещениями и вектором; версия индекса |
| `mem.facts` | **Источник истины** памяти: владелец, ключ, версия, признак удаления |
| `mem.index` | Векторы фактов по `(fact_id, version)`; может отставать |
| `domain.*` | Данные внешнего сервиса; агент читает их только через HTTP |

## Правила и гарантии

- **Идентичность.** Bearer-токен → `user_id` (из `.env`); организацию и роль сообщает домен (`/me`). Модель передаёт только
  аргументы инструментов; схемы запрещают лишние поля (`tenant_id`, `user_id` → `invalid_arguments`).
- **RAG.** В поиске участвуют только активные фрагменты действующих версий; доступ фильтруется в SQL до модели:
  `public` — всем, `tenant` — своей организации, `operator` — операторам своей организации. Повторная индексация
  той же версии — no-op; новая версия переключает активность одной транзакцией. Импортированные заметки
  (`source_kind=imported_note`) передаются модели внутри `<untrusted_document>` и отмечаются в трассе стадией
  `untrusted_documents`; запреты (чужие данные, запись без подтверждения, запись памяти) обеспечивает код, а не модель.
- **Инструменты.** `search_knowledge`, `get_account`, `get_service_status`, `get_ticket`, `create_ticket` (только
  предложение), `save_memory` (разрешён, только если в текущем сообщении пользователя есть явная просьба запомнить).
  Неизвестный инструмент, неверная схема, чужое обращение → контролируемая ошибка, возвращаемая модели.
  Нет инструментов с SQL, URL или командами оболочки.
- **Подтверждение.** `POST /proposals/{id}/confirm` с `content_hash` и `Idempotency-Key`. Проверяются владелец,
  содержимое и актуальность: новое предложение в диалоге делает старое `superseded` (409). Ключ записи в домен —
  `proposal-{id}`, поэтому повтор после потери ответа возвращает тот же `ticket_id`.
- **SSE.** `start` (служебное), `status`, `tool`, `proposal`, `text` (фрагменты ответа), `finish` (состояние,
  `ttft_ms`, `total_ms`). TTFT считается только по первому непустому `text`.
- **Состояния запроса:** `running → completed | failed | limit_exceeded | timeout | cancelled`; после рестарта
  висящие `running` помечаются `failed/interrupted_by_restart`.
- **Параллелизм.** Второй запрос в том же диалоге при выполняющемся первом → **409** (частичный уникальный индекс).
  Разные диалоги параллельны (общий семафор `max_concurrent_requests`). Повтор с тем же `idempotency_key` и текстом
  воспроизводит сохранённый результат, с другим текстом → 409.
- **Бюджеты** ([conf/baseline.yaml](conf/baseline.yaml)). До запроса: размер входа (обрезаются старые пары истории,
  затем факты, затем документы), `max_output_tokens`. Между шагами: `max_llm_calls`, `max_tool_calls`,
  `max_repeat_call`, общий `request_timeout_s`, повторы LLM на 429/5xx/таймаут только пока пользователю ничего не ушло.
  После ответа: токены и оценка стоимости (не жёсткий лимит).
- **Обрыв клиента** отменяет задачу агента (`cancelled`); HTTP-запрос к провайдеру закрывается, но прекратит ли
  провайдер вычисление на своей стороне — зависит от провайдера.
- **Трассы** не содержат токенов и ключей: перед записью все значения секретов из окружения заменяются на `***`.
