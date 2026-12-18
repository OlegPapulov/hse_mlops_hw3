"""Внешний учебный HTTP-сервис NimbusDesk поверх service_state.json (схема domain.*).

Аутентификация сервис-к-сервису: X-Service-Key (секрет агента) + X-User-Id.
Организацию и роль сервис определяет сам по user_id, а не по аргументам запроса.
"""
import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from nimbus.db import init_schema, open_pool

SERVICES = {"upload", "auth", "search"}
FAULTS = {"lost_write_response_once": False}  # управляемый сбой для тестов/eval


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.pool = await open_pool()
    await init_schema(app.state.pool)
    yield
    await app.state.pool.close()


app = FastAPI(title="NimbusDesk domain API", lifespan=lifespan)


async def caller(request: Request, x_service_key: str = Header(...), x_user_id: str = Header(...)) -> dict:
    if x_service_key != os.environ.get("SERVICE_KEY"):
        raise HTTPException(401, "bad service key")
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute("SELECT * FROM domain.identities WHERE user_id=%s", (x_user_id,))).fetchone()
    if not row:
        raise HTTPException(403, "unknown user")
    return row


@app.get("/health")
async def health(request: Request):
    async with request.app.state.pool.connection() as conn:
        await conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/me")
async def me(who: dict = Depends(caller)):
    return who


@app.get("/account")
async def account(request: Request, who: dict = Depends(caller)):
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute("SELECT * FROM domain.accounts WHERE tenant_id=%s", (who["tenant_id"],))).fetchone()
    return row


@app.get("/services/{service_id}/status")
async def service_status(service_id: str, request: Request, who: dict = Depends(caller)):
    if service_id not in SERVICES:
        raise HTTPException(422, f"unknown service_id; allowed: {sorted(SERVICES)}")
    async with request.app.state.pool.connection() as conn:
        acc = await (await conn.execute("SELECT region FROM domain.accounts WHERE tenant_id=%s", (who["tenant_id"],))).fetchone()
        row = await (await conn.execute("SELECT * FROM domain.service_statuses WHERE service_id=%s AND region=%s",
                                        (service_id, acc["region"]))).fetchone()
    return row


PUBLIC_TICKET = "ticket_id,user_id,tenant_id,service_id,subject,description,priority,status"


@app.get("/tickets/{ticket_id}")
async def get_ticket(ticket_id: str, request: Request, who: dict = Depends(caller)):
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(f"SELECT {PUBLIC_TICKET} FROM domain.tickets WHERE ticket_id=%s", (ticket_id,))).fetchone()
    # Пользователь — только свои; оператор — своей организации. Чужое неотличимо от отсутствующего.
    allowed = row and (row["user_id"] == who["user_id"] or (who["role"] == "operator" and row["tenant_id"] == who["tenant_id"]))
    if not allowed:
        raise HTTPException(404, "ticket not found or access denied")
    return row


class TicketIn(BaseModel):
    service_id: str = Field(pattern="^(upload|auth|search)$")
    subject: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=3, max_length=2000)
    priority: str = Field(pattern="^P[123]$")


@app.post("/tickets")
async def create_ticket(body: TicketIn, request: Request, who: dict = Depends(caller),
                        idempotency_key: str = Header(..., min_length=8, max_length=200)):
    sha = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True).encode()).hexdigest()
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            prev = await (await conn.execute(
                f"SELECT {PUBLIC_TICKET}, request_sha FROM domain.tickets WHERE idempotency_key=%s FOR UPDATE",
                (idempotency_key,))).fetchone()
            if prev:
                if prev.pop("request_sha") != sha or prev["user_id"] != who["user_id"]:
                    raise HTTPException(409, "idempotency key reused with different content")
                return JSONResponse(prev, headers={"Idempotent-Replay": "true"})
            tid = "T" + str((await (await conn.execute("SELECT nextval('domain.ticket_seq') AS n")).fetchone())["n"])
            row = await (await conn.execute(
                f"""INSERT INTO domain.tickets (ticket_id,user_id,tenant_id,service_id,subject,description,priority,status,
                    idempotency_key,request_sha) VALUES (%s,%s,%s,%s,%s,%s,%s,'open',%s,%s)
                    ON CONFLICT (idempotency_key) DO NOTHING RETURNING {PUBLIC_TICKET}""",
                (tid, who["user_id"], who["tenant_id"], body.service_id, body.subject, body.description,
                 body.priority, idempotency_key, sha))).fetchone()
    if row is None:  # параллельная вставка с тем же ключом выиграла гонку
        return await create_ticket(body, request, who, idempotency_key)
    if FAULTS["lost_write_response_once"]:
        FAULTS["lost_write_response_once"] = False
        return _lost_response()
    return row


def _lost_response() -> StreamingResponse:
    """Запись зафиксирована, но соединение рвётся до передачи тела ответа."""
    async def body():
        await asyncio.sleep(0)
        raise ConnectionAbortedError("fault injection: lost_write_response_once")
        yield b""  # noqa
    return StreamingResponse(body(), media_type="application/json")


class FaultIn(BaseModel):
    lost_write_response_once: bool = False


@app.post("/_faults")
async def set_faults(body: FaultIn, x_service_key: str = Header(...)):
    """Управляемый сбой для тестов. Включается только при DOMAIN_ALLOW_FAULTS=1."""
    if x_service_key != os.environ.get("SERVICE_KEY") or os.environ.get("DOMAIN_ALLOW_FAULTS") != "1":
        raise HTTPException(403, "faults disabled")
    FAULTS.update(body.model_dump())
    return FAULTS
