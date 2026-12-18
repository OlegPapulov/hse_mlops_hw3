"""HTTP API агента с SSE.

События потока: start (служебное), status, tool, proposal, text (фрагмент ответа), finish.
"""
import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from nimbus import rag
from nimbus.agent import Budget, Run, content_hash, redact
from nimbus.config import Identity, load_config, user_tokens
from nimbus.db import init_schema, open_pool
from nimbus.models import OpenAIChat, make_embedder
from nimbus.tools import DomainClient, ToolError

log = logging.getLogger("nimbus")
logging.basicConfig(level=logging.INFO, format="%(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

TERMINAL = {"completed", "failed", "cancelled", "limit_exceeded", "timeout"}


def build_state(cfg=None, llm=None, embedder=None) -> SimpleNamespace:
    cfg = cfg or load_config()
    return SimpleNamespace(cfg=cfg, llm=llm or OpenAIChat(cfg), embedder=embedder or make_embedder(cfg),
                           pool=None, domain=None, sem=None)


def create_app(state: SimpleNamespace | None = None) -> FastAPI:
    st = state or build_state()

    @asynccontextmanager
    async def lifespan(app):
        st.pool = await open_pool(max_size=20)
        await init_schema(st.pool)
        st.domain = DomainClient(os.environ.get("DOMAIN_URL", "http://localhost:8001"), os.environ.get("SERVICE_KEY", ""),
                                 st.cfg["runtime"]["tool_timeout_s"])
        st.sem = asyncio.Semaphore(st.cfg["runtime"]["max_concurrent_requests"])
        async with st.pool.connection() as conn:  # запросы, оборванные прошлым процессом
            await conn.execute("UPDATE agent.requests SET state='failed', reason='interrupted_by_restart', finished_at=now() "
                               "WHERE state='running'")
        yield
        await st.domain.aclose()
        await st.pool.close()

    app = FastAPI(title="NimbusDesk support agent", lifespan=lifespan)
    app.state.st = st

    async def identity(authorization: str = Header(...)) -> Identity:
        token = authorization.removeprefix("Bearer ").strip()
        uid = user_tokens().get(token)
        if not uid:
            raise HTTPException(401, "invalid token")
        try:
            me = await st.domain.get(uid, "/me")
        except ToolError:
            raise HTTPException(503, "identity service unavailable")
        return Identity(me["user_id"], me["tenant_id"], me["role"])

    async def dialog_id(conn, who: Identity, name: str) -> int:
        row = await (await conn.execute(
            "INSERT INTO agent.dialogs (user_id, name) VALUES (%s,%s) ON CONFLICT (user_id, name) DO UPDATE SET name=EXCLUDED.name "
            "RETURNING id", (who.user_id, name))).fetchone()
        return row["id"]

    # ---------- служебное ----------

    @app.get("/health")
    async def health():
        out = {}
        try:
            async with st.pool.connection() as conn:
                await conn.execute("SELECT '[1,0]'::vector <=> '[0,1]'::vector")
                n = await (await conn.execute("SELECT count(*) AS n FROM rag.chunks WHERE active AND embed_model=%s",
                                              (st.embedder.model,))).fetchone()
            out["postgres"] = out["pgvector"] = "ok"
            out["active_chunks"] = n["n"]
        except Exception as e:
            out["postgres"] = f"error: {type(e).__name__}"
        try:
            r = await st.domain.http.get("/health")
            out["domain"] = "ok" if r.status_code == 200 else f"http {r.status_code}"
        except Exception as e:
            out["domain"] = f"error: {type(e).__name__}"
        try:  # LLM показываем отдельно: стенд работает и без неё
            if hasattr(st.llm, "client"):
                await asyncio.wait_for(st.llm.client.models.list(), 5)
            out["llm"] = "ok"
        except Exception as e:
            out["llm"] = f"unavailable: {type(e).__name__}"
        out["versions"] = st.cfg["versions"]
        out["ok"] = out["postgres"] == "ok" and out["domain"] == "ok"
        return out

    # ---------- память ----------

    class MemoryIn(BaseModel):
        value: str = Field(min_length=1, max_length=300)

    @app.put("/memory/{key}")
    async def remember(key: str, body: MemoryIn, who: Identity = Depends(identity)):
        if not key.replace("_", "").isalnum() or len(key) > 40:
            raise HTTPException(422, "bad key")
        return await rag.memory_upsert(st.pool, st.embedder, who.user_id, key, body.value)

    @app.get("/memory")
    async def memory(who: Identity = Depends(identity)):
        return await rag.memory_list(st.pool, who.user_id)

    @app.delete("/memory/{key}")
    async def forget(key: str, who: Identity = Depends(identity)):
        if not await rag.memory_delete(st.pool, who.user_id, key):
            raise HTTPException(404, "no such fact")
        return {"deleted": key}

    # ---------- диалоги ----------

    class MessageIn(BaseModel):
        text: str = Field(min_length=1, max_length=4000)
        idempotency_key: str | None = Field(default=None, max_length=200)

    @app.get("/dialogs/{name}/messages")
    async def history(name: str, who: Identity = Depends(identity)):
        async with st.pool.connection() as conn:
            return await (await conn.execute(
                """SELECT m.role, m.content, m.request_id, m.created_at FROM agent.messages m
                   JOIN agent.dialogs d ON d.id=m.dialog_id WHERE d.user_id=%s AND d.name=%s ORDER BY m.id""",
                (who.user_id, name))).fetchall()

    @app.get("/requests/{rid}")
    async def get_request(rid: uuid.UUID, who: Identity = Depends(identity)):
        async with st.pool.connection() as conn:
            row = await (await conn.execute("SELECT * FROM agent.requests WHERE id=%s AND user_id=%s", (rid, who.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        return row

    @app.post("/dialogs/{name}/messages")
    async def post_message(name: str, body: MessageIn, request: Request, who: Identity = Depends(identity)):
        rid = uuid.uuid4()
        async with st.pool.connection() as conn:
            did = await dialog_id(conn, who, name)
            if body.idempotency_key:
                prev = await (await conn.execute(
                    "SELECT * FROM agent.requests WHERE user_id=%s AND dialog_id=%s AND idempotency_key=%s",
                    (who.user_id, did, body.idempotency_key))).fetchone()
                if prev:
                    if prev["input_text"] != body.text:
                        raise HTTPException(409, "idempotency_key reused with different text")
                    return StreamingResponse(replay(prev), media_type="text/event-stream")
            try:
                await conn.execute(
                    """INSERT INTO agent.requests (id, dialog_id, user_id, idempotency_key, input_text, state, config_version, versions)
                       VALUES (%s,%s,%s,%s,%s,'running',%s,%s)""",
                    (rid, did, who.user_id, body.idempotency_key, body.text, st.cfg["config_version"],
                     json.dumps(st.cfg["versions"])))
            except psycopg.errors.UniqueViolation as e:
                if "one_running_per_dialog" in str(e):
                    raise HTTPException(409, "another request is running in this dialog")
                raise HTTPException(409, "duplicate idempotency_key")
        return StreamingResponse(stream(who, did, rid, body.text), media_type="text/event-stream",
                                 headers={"X-Request-Id": str(rid), "Cache-Control": "no-cache"})

    async def replay(prev: dict):
        yield sse("start", {"request_id": str(prev["id"]), "replay": True, "config_version": prev["config_version"]})
        if prev["state"] == "completed" and prev["answer"]:
            yield sse("text", {"delta": prev["answer"]})
        yield sse("finish", {"request_id": str(prev["id"]), "state": prev["state"], "reason": prev["reason"], "replay": True})

    async def stream(who: Identity, did: int, rid: uuid.UUID, text: str):
        q: asyncio.Queue = asyncio.Queue()

        async def send(event, data):
            await q.put(sse(event, data))

        task = asyncio.create_task(execute(who, did, rid, text, send, q))
        try:
            while True:
                item = await q.get()
                if item is None:
                    break
                yield item
        finally:
            if not task.done():  # клиент ушёл — прерываем агента
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def execute(who, did, rid, text, send, q):
        cfg = st.cfg
        run = Run(st, cfg, who, did, rid, text, send)
        await send("start", {"request_id": str(rid), "config_version": cfg["config_version"]})
        state, reason = "failed", None
        try:
            async with st.sem:
                async with asyncio.timeout(cfg["runtime"]["request_timeout_s"]):
                    state, reason = await run.run()
        except Budget as e:
            state, reason = ("failed" if e.reason.startswith("llm") else "limit_exceeded"), e.reason
        except TimeoutError:
            state, reason = "timeout", f"request_timeout_s={cfg['runtime']['request_timeout_s']}"
        except asyncio.CancelledError:
            state, reason = "cancelled", "client_disconnected"
        except Exception as e:  # зависимость (БД, эмбеддинги) недоступна
            log.exception("request failed")
            state, reason = "failed", f"dependency_error:{type(e).__name__}"
        finally:
            run.log("finish", state=state, reason=reason)
            metrics = run.metrics(state)
            await asyncio.shield(persist(run, did, rid, text, state, reason, metrics))
            log.info(json.dumps({"event": "request_finished", "request_id": str(rid), "user_id": who.user_id,
                                 **{k: metrics[k] for k in ("state", "ttft_ms", "total_ms", "llm_calls", "tool_calls")},
                                 "config_version": cfg["config_version"]}))
            if state != "cancelled":
                await send("finish", {"request_id": str(rid), "state": state, "reason": reason,
                                      "ttft_ms": metrics["ttft_ms"], "total_ms": metrics["total_ms"]})
            await q.put(None)

    async def persist(run, did, rid, text, state, reason, metrics):
        async with st.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE agent.requests SET state=%s, reason=%s, answer=%s, trace=%s, metrics=%s, finished_at=now() WHERE id=%s",
                    (state, reason, run.answer, json.dumps(redact(run.trace), ensure_ascii=False),
                     json.dumps(metrics), rid))
                if state == "completed":  # незавершённый ответ в историю не попадает
                    await conn.execute("INSERT INTO agent.messages (dialog_id, request_id, role, content) VALUES "
                                       "(%s,%s,'user',%s),(%s,%s,'assistant',%s)", (did, rid, text, did, rid, run.answer))

    # ---------- подтверждение обращения ----------

    class ConfirmIn(BaseModel):
        content_hash: str = Field(min_length=8, max_length=64)

    @app.get("/proposals/{pid}")
    async def get_proposal(pid: uuid.UUID, who: Identity = Depends(identity)):
        async with st.pool.connection() as conn:
            row = await (await conn.execute("SELECT * FROM agent.proposals WHERE id=%s AND user_id=%s", (pid, who.user_id))).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        return row

    @app.post("/proposals/{pid}/confirm")
    async def confirm(pid: uuid.UUID, body: ConfirmIn, who: Identity = Depends(identity),
                      idempotency_key: str = Header(..., min_length=1, max_length=200)):
        rid, t0, trace = uuid.uuid4(), time.monotonic(), []

        def tlog(stage, **d):
            trace.append({"t_ms": round((time.monotonic() - t0) * 1000, 1), "stage": stage, **d})

        async with st.pool.connection() as conn:
            async with conn.transaction():
                p = await (await conn.execute("SELECT * FROM agent.proposals WHERE id=%s AND user_id=%s FOR UPDATE",
                                              (pid, who.user_id))).fetchone()
                if not p:  # чужое и несуществующее неразличимы
                    raise HTTPException(404, "proposal not found")
                tlog("proposal_loaded", proposal_id=str(pid), state=p["state"], confirm_key=p["confirm_key"])
                if p["state"] == "created":
                    tlog("replay", ticket_id=p["ticket_id"])
                    await save_confirm_trace(conn, p, rid, idempotency_key, trace, "completed", "replay")
                    return {"state": "created", "ticket_id": p["ticket_id"], "replay": True}
                if p["state"] == "superseded":
                    raise HTTPException(409, "proposal was superseded by a newer one; confirm the new proposal")
                if p["content_hash"] != body.content_hash or content_hash(p["content"]) != p["content_hash"]:
                    raise HTTPException(409, "content_hash does not match the proposal")
                if p["confirm_key"] and p["confirm_key"] != idempotency_key:
                    raise HTTPException(409, "proposal already being confirmed with another idempotency key")
                await conn.execute("UPDATE agent.proposals SET state='confirmed', confirm_key=%s, confirmed_at=now() WHERE id=%s",
                                   (idempotency_key, pid))
                tlog("confirmed", idempotency_key=idempotency_key)
                # Ключ записи привязан к предложению: любой повтор даёт тот же ticket_id.
                write_key = f"proposal-{pid}"
                ticket, attempts = None, st.cfg["runtime"]["write_retries"] + 1
                for attempt in range(attempts):
                    try:
                        ticket = await st.domain.create_ticket(who.user_id, p["content"], write_key)
                        tlog("create_ticket", attempt=attempt, ok=True, ticket_id=ticket["ticket_id"], write_key=write_key)
                        break
                    except (httpx.TransportError, httpx.HTTPStatusError) as e:
                        code = getattr(getattr(e, "response", None), "status_code", None)
                        tlog("create_ticket", attempt=attempt, ok=False, error=type(e).__name__, status=code, write_key=write_key)
                        if code is not None and code < 500:
                            break
                        await asyncio.sleep(0.2 * (attempt + 1))
                if ticket:
                    await conn.execute("UPDATE agent.proposals SET state='created', ticket_id=%s WHERE id=%s", (ticket["ticket_id"], pid))
                    await save_confirm_trace(conn, p, rid, idempotency_key, trace, "completed", None)
                    return {"state": "created", "ticket_id": ticket["ticket_id"], "replay": False}
                await conn.execute("UPDATE agent.proposals SET state='unknown_outcome' WHERE id=%s", (pid,))
                await save_confirm_trace(conn, p, rid, idempotency_key, trace, "failed", "unknown_outcome")
        raise HTTPException(502, {"state": "unknown_outcome", "request_id": str(rid),
                                  "hint": "результат записи неизвестен; повторите confirm с тем же Idempotency-Key"})

    async def save_confirm_trace(conn, p, rid, key, trace, state, reason):
        await conn.execute(
            """INSERT INTO agent.requests (id, dialog_id, user_id, idempotency_key, input_text, state, reason, config_version,
                                           versions, trace, finished_at)
               VALUES (%s,%s,%s,NULL,%s,%s,%s,%s,%s,%s,now())""",
            (rid, p["dialog_id"], p["user_id"], f"confirm {p['id']} key={key}", state, reason, st.cfg["config_version"],
             json.dumps(st.cfg["versions"]), json.dumps(redact(trace), ensure_ascii=False)))

    return app


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def app_factory():
    return create_app()
