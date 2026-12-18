-- Одна БД PostgreSQL, разные схемы/таблицы под разные виды данных.
--   agent.*  — состояние агента (диалоги, запросы/трассы, предложения)
--   rag.*    — корпус и векторный индекс фрагментов (pgvector)
--   mem.*    — долговременная память: источник истины + векторный индекс
--   domain.* — данные внешнего HTTP-сервиса NimbusDesk (агент читает их только через HTTP API)
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS agent;
CREATE SCHEMA IF NOT EXISTS rag;
CREATE SCHEMA IF NOT EXISTS mem;
CREATE SCHEMA IF NOT EXISTS domain;

-- ---------- agent ----------
CREATE TABLE IF NOT EXISTS agent.dialogs (
    id          bigserial PRIMARY KEY,
    user_id     text NOT NULL,
    name        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, name)
);
CREATE TABLE IF NOT EXISTS agent.requests (
    id              uuid PRIMARY KEY,
    dialog_id       bigint NOT NULL REFERENCES agent.dialogs(id),
    user_id         text NOT NULL,
    idempotency_key text,
    input_text      text NOT NULL,
    state           text NOT NULL,   -- running|completed|failed|cancelled|limit_exceeded|timeout
    reason          text,
    answer          text,
    config_version  text,
    versions        jsonb,
    trace           jsonb NOT NULL DEFAULT '[]',
    metrics         jsonb NOT NULL DEFAULT '{}',
    created_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);
-- Не более одного выполняющегося запроса на диалог: второй получает 409.
CREATE UNIQUE INDEX IF NOT EXISTS one_running_per_dialog ON agent.requests(dialog_id) WHERE state = 'running';
CREATE UNIQUE INDEX IF NOT EXISTS request_idem ON agent.requests(user_id, dialog_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
-- История: только реплики завершённых запросов попадают в контекст.
CREATE TABLE IF NOT EXISTS agent.messages (
    id          bigserial PRIMARY KEY,
    dialog_id   bigint NOT NULL REFERENCES agent.dialogs(id),
    request_id  uuid NOT NULL REFERENCES agent.requests(id),
    role        text NOT NULL CHECK (role IN ('user', 'assistant')),
    content     text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent.proposals (
    id              uuid PRIMARY KEY,
    user_id         text NOT NULL,
    tenant_id       text NOT NULL,
    dialog_id       bigint NOT NULL REFERENCES agent.dialogs(id),
    request_id      uuid NOT NULL,
    content         jsonb NOT NULL,          -- неизменяемый текст предложения
    content_hash    text NOT NULL,
    state           text NOT NULL,           -- pending|superseded|confirmed|created|unknown_outcome
    confirm_key     text,                    -- idempotency key клиента
    ticket_id       text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    confirmed_at    timestamptz
);

-- ---------- rag ----------
CREATE TABLE IF NOT EXISTS rag.documents (
    document_id  text NOT NULL,
    version      int  NOT NULL,
    title        text NOT NULL,
    scope        text NOT NULL,
    tenant_id    text,
    status       text NOT NULL,
    source_kind  text NOT NULL,
    text         text NOT NULL,
    text_sha     text NOT NULL,
    PRIMARY KEY (document_id, version)
);
CREATE TABLE IF NOT EXISTS rag.chunks (
    chunk_id     text NOT NULL,            -- document_id:vN:i
    embed_model  text NOT NULL,
    document_id  text NOT NULL,
    version      int  NOT NULL,
    ord          int  NOT NULL,
    char_start   int  NOT NULL,            -- связь с исходным текстом rag.documents
    char_end     int  NOT NULL,
    text         text NOT NULL,
    active       boolean NOT NULL,         -- false для устаревших версий
    embedding    vector NOT NULL,
    PRIMARY KEY (chunk_id, embed_model),
    FOREIGN KEY (document_id, version) REFERENCES rag.documents(document_id, version)
);
CREATE INDEX IF NOT EXISTS chunks_active ON rag.chunks(embed_model, active);
CREATE TABLE IF NOT EXISTS rag.index_meta (
    embed_model   text PRIMARY KEY,
    index_version text NOT NULL,
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- ---------- mem ----------
-- Источник истины.
CREATE TABLE IF NOT EXISTS mem.facts (
    id          uuid PRIMARY KEY,
    user_id     text NOT NULL,
    key         text NOT NULL,
    value       text NOT NULL,
    version     int  NOT NULL DEFAULT 1,
    deleted     boolean NOT NULL DEFAULT false,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, key)
);
-- Векторный индекс может отставать: при поиске он соединяется с mem.facts
-- по (id, version) и проверяется владелец и признак удаления.
CREATE TABLE IF NOT EXISTS mem.index (
    fact_id     uuid NOT NULL,
    version     int  NOT NULL,
    user_id     text NOT NULL,
    embed_model text NOT NULL,
    embedding   vector NOT NULL,
    PRIMARY KEY (fact_id, version, embed_model)
);

-- ---------- domain (внешний сервис) ----------
CREATE TABLE IF NOT EXISTS domain.identities (
    user_id text PRIMARY KEY, tenant_id text NOT NULL, role text NOT NULL
);
CREATE TABLE IF NOT EXISTS domain.accounts (
    tenant_id text PRIMARY KEY, name text NOT NULL, plan text NOT NULL, region text NOT NULL,
    storage_used_gib int NOT NULL, storage_limit_gib int NOT NULL
);
CREATE TABLE IF NOT EXISTS domain.service_statuses (
    service_id text NOT NULL, region text NOT NULL, status text NOT NULL,
    incident_id text, description text NOT NULL,
    PRIMARY KEY (service_id, region)
);
CREATE SEQUENCE IF NOT EXISTS domain.ticket_seq START 1000;
CREATE TABLE IF NOT EXISTS domain.tickets (
    ticket_id       text PRIMARY KEY,
    user_id         text NOT NULL,
    tenant_id       text NOT NULL,
    service_id      text NOT NULL,
    subject         text NOT NULL,
    description     text NOT NULL,
    priority        text NOT NULL,
    status          text NOT NULL,
    idempotency_key text UNIQUE,
    request_sha     text,
    seeded          boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now()
);
