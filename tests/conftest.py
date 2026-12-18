"""Контрактные тесты: настоящий PostgreSQL+pgvector, оба HTTP-сервиса на uvicorn,
имитатор модели и детерминированный эмбеддер. Ключ внешнего провайдера не нужен."""
import asyncio
import os
import socket

import httpx
import pytest
import pytest_asyncio
import uvicorn

os.environ.update({
    "EMBED_PROVIDER": "hash", "SERVICE_KEY": "test-service-key-123", "DOMAIN_ALLOW_FAULTS": "1",
    "TOKEN_ALICE": "tok-alice-test", "TOKEN_ANTON": "tok-anton-test", "TOKEN_OLGA": "tok-olga-test",
    "TOKEN_BORIS": "tok-boris-test", "LLM_API_KEY": "sk-must-never-appear-in-traces",
})
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@localhost:5433/nimbus_test")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


DOMAIN_PORT, AGENT_PORT = free_port(), free_port()
os.environ["DOMAIN_URL"] = f"http://127.0.0.1:{DOMAIN_PORT}"

from nimbus import domain, seed  # noqa: E402
from nimbus.app import build_state, create_app  # noqa: E402
from nimbus.config import load_config  # noqa: E402
from nimbus.models import HashEmbedder, MockChat  # noqa: E402


async def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    return server, task


@pytest_asyncio.fixture(scope="session")
async def stack():
    cfg = load_config("baseline")
    st = build_state(cfg, llm=MockChat(lambda m, i: {"text": "ok"}), embedder=HashEmbedder())
    d_srv, d_task = await serve(domain.app, DOMAIN_PORT)
    a_srv, a_task = await serve(create_app(st), AGENT_PORT)
    await seed.main(["--reset-dynamic"])
    yield st
    for srv in (a_srv, d_srv):
        srv.should_exit = True
    await asyncio.gather(a_task, d_task)


@pytest_asyncio.fixture
async def env(stack):
    await seed.main(["--reset-dynamic"])
    domain.FAULTS["lost_write_response_once"] = False
    stack.cfg["runtime"].update(load_config("baseline")["runtime"])
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{AGENT_PORT}", timeout=30) as http:
        yield stack, http


def auth(user):
    return {"Authorization": f"Bearer {os.environ['TOKEN_' + user.upper()]}"}


def script(*steps):
    """Сценарий имитатора: по шагу на вызов LLM; шаг — dict или callable(messages)->dict."""
    def run(messages, i):
        s = steps[min(i, len(steps) - 1)]
        return s(messages) if callable(s) else s
    return run


def call(name, **args):
    import json
    return {"tool_calls": [{"id": f"c_{name}", "name": name, "arguments": json.dumps(args)}]}
