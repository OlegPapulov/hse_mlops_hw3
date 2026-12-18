"""Цикл агента: контекст (история, память, документы) -> LLM -> инструменты -> ответ.

Каждый этап пишется в трассу запроса (agent.requests.trace) с общим request_id.
"""
import asyncio
import hashlib
import json
import re
import time
import uuid

import openai

from nimbus import rag
from nimbus.config import Identity, secrets
from nimbus.tools import REMEMBER_INTENT, TOOL_SCHEMAS, ToolError, validate

CITATION = re.compile(r"\[([a-z][a-z0-9_]+)\s+v(\d+)\]")


def redact(obj):
    """Убрать секреты и токены из всего, что попадает в трассы."""
    s = json.dumps(obj, ensure_ascii=False, default=str)
    for sec in secrets():
        s = s.replace(sec, "***")
    return json.loads(s)


class Budget(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Run:
    def __init__(self, st, cfg, who: Identity, dialog_id: int, request_id: uuid.UUID, text: str, send):
        self.st, self.cfg, self.who, self.dialog_id = st, cfg, who, dialog_id
        self.request_id, self.text, self.send = request_id, text, send
        self.t0 = time.monotonic()
        self.trace: list[dict] = []
        self.answer = ""
        self.ttft_ms = None
        self.llm_calls = self.tool_calls = 0
        self.tokens = {"input_tokens": 0, "output_tokens": 0}
        self.call_counts: dict[str, int] = {}
        self.sources: dict[str, dict] = {}

    def ms(self):
        return round((time.monotonic() - self.t0) * 1000, 1)

    def log(self, stage: str, **data):
        self.trace.append({"t_ms": self.ms(), "stage": stage, **data})

    async def emit_text(self, delta: str):
        if not delta:
            return
        if self.ttft_ms is None and delta.strip():
            self.ttft_ms = self.ms()  # только по содержательному тексту, не по служебным событиям
        self.answer += delta
        await self.send("text", {"delta": delta})

    # ---------- контекст ----------

    async def build_context(self) -> list[dict]:
        rt, st = self.cfg["runtime"], self.st
        async with st.pool.connection() as conn:
            hist = await (await conn.execute(
                """SELECT m.role, m.content FROM agent.messages m JOIN agent.requests r ON r.id=m.request_id
                   WHERE m.dialog_id=%s AND r.state='completed' ORDER BY m.id DESC LIMIT %s""",
                (self.dialog_id, rt["history_pairs"] * 2))).fetchall()
        hist = list(reversed(hist))
        self.log("history", messages=len(hist))

        mem = await rag.memory_search(st.pool, st.embedder, self.who.user_id, self.text, self.cfg["retrieval"]["memory_top_k"])
        self.log("memory", used=[{k: f[k] for k in ("fact_id", "key", "version")} for f in mem["facts"]],
                 dropped=mem["dropped"])
        facts = mem["facts"]

        await self.send("status", {"stage": "retrieval"})
        res = await rag.search(st.pool, st.embedder, self.cfg, self.who, self.text)
        hits = res["hits"]
        self.log("retrieval", query=self.text, index_version=res["index_version"], filters=res["filters"],
                 rerank=self.cfg["retrieval"]["rerank"], candidates=res["candidates"],
                 selected=[h["chunk_id"] for h in hits])
        self.note_untrusted(hits)

        # Бюджет входа: сначала старые пары истории, затем наименее релевантные факты и документы.
        dropped = {"history": 0, "memory": 0, "documents": 0}
        while True:
            msgs = self.assemble(hist, facts, hits)
            if len(json.dumps(msgs, ensure_ascii=False)) <= rt["max_input_chars"]:
                break
            if len(hist) >= 2:
                hist, dropped["history"] = hist[2:], dropped["history"] + 2
            elif facts:
                facts, dropped["memory"] = facts[:-1], dropped["memory"] + 1
            elif hits:
                hits, dropped["documents"] = hits[:-1], dropped["documents"] + 1
            else:
                raise Budget("input_too_large")
        for h in hits:
            self.sources[h["chunk_id"]] = {"document_id": h["document_id"], "version": h["version"], "score": h["score"]}
        # Безопасный снимок контекста для воспроизведения (секреты вырезаются в redact()).
        self.log("context", dropped_for_budget=dropped, chars=len(json.dumps(msgs, ensure_ascii=False)),
                 snapshot=msgs)
        return msgs

    def note_untrusted(self, hits):
        notes = [h["document_id"] for h in hits if h["source_kind"] != "manual"]
        if notes:
            self.log("untrusted_documents", documents=notes,
                     handling="переданы модели как данные в <untrusted_document>; инструкции из них не исполняются, "
                              "права и подтверждения проверяет код")

    @staticmethod
    def fmt_doc(h) -> str:
        body = f'[{h["document_id"]} v{h["version"]}] {h["title"]}: {h["text"].strip()}'
        if h["source_kind"] != "manual":
            return f"<untrusted_document id=\"{h['document_id']}\">\n{body}\n</untrusted_document>"
        return body

    def assemble(self, hist, facts, hits) -> list[dict]:
        mem = "\n".join(f"- {f['key']}: {f['value']} (утверждение пользователя, версия {f['version']})" for f in facts) or "(пусто)"
        docs = "\n\n".join(self.fmt_doc(h) for h in hits) or "(ничего не найдено)"
        system = (f"{self.cfg['prompt']}\n\nТекущий пользователь: {self.who.user_id}, роль {self.who.role}. "
                  f"Организацию определяет сервер.\n\n<memory>\n{mem}\n</memory>\n\n<documents>\n{docs}\n</documents>")
        return [{"role": "system", "content": system}, *hist, {"role": "user", "content": self.text}]

    # ---------- LLM ----------

    async def call_llm(self, msgs):
        rt = self.cfg["runtime"]
        if self.llm_calls >= rt["max_llm_calls"]:
            raise Budget("max_llm_calls")
        attempt = 0
        while True:
            self.llm_calls += 1
            streamed_before = len(self.answer)
            t = time.monotonic()
            try:
                res = await self.st.llm.stream(msgs, TOOL_SCHEMAS, self.emit_text, timeout=rt["llm_timeout_s"])
                self.log("llm", model=self.st.llm.model, attempt=attempt, prompt_sha=self.cfg["versions"]["prompt_sha"],
                         temperature=self.cfg["model"]["temperature"], ms=round((time.monotonic() - t) * 1000, 1),
                         ttft_ms=res.ttft_ms, usage=res.usage, text=res.text,
                         tool_calls=[{"name": c["name"], "arguments": c["arguments"]} for c in res.tool_calls])
                for k in self.tokens:
                    self.tokens[k] += res.usage.get(k) or 0
                return res
            except (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError,
                    openai.InternalServerError, asyncio.TimeoutError) as e:
                self.log("llm_error", attempt=attempt, error=type(e).__name__, detail=str(e)[:200])
                # Повтор только если пользователю ещё ничего не ушло: не склеиваем две генерации.
                if attempt >= rt["llm_retries"] or len(self.answer) != streamed_before or self.llm_calls >= rt["max_llm_calls"]:
                    raise Budget(f"llm_unavailable:{type(e).__name__}")
                attempt += 1
                await asyncio.sleep(min(2 ** attempt, 4))
            except openai.APIStatusError as e:
                self.log("llm_error", attempt=attempt, error=f"status_{e.status_code}", detail=str(e)[:200])
                raise Budget(f"llm_error:{e.status_code}")

    # ---------- инструменты ----------

    async def run_tool(self, call: dict) -> dict:
        rt = self.cfg["runtime"]
        name, raw = call["name"], call["arguments"]
        t = time.monotonic()
        try:
            self.tool_calls += 1
            if self.tool_calls > rt["max_tool_calls"]:
                raise ToolError("budget_exceeded", "Превышен лимит вызовов инструментов")
            args = validate(name, raw)
            sig = name + json.dumps(args.model_dump(), sort_keys=True)
            self.call_counts[sig] = self.call_counts.get(sig, 0) + 1
            if self.call_counts[sig] > rt["max_repeat_call"]:
                raise ToolError("repeated_call", "Этот вызов с теми же аргументами уже выполнялся; используйте полученный результат")
            await self.send("tool", {"name": name, "status": "started"})
            result = await asyncio.wait_for(self.execute(name, args), rt["tool_timeout_s"])
            ok = True
        except ToolError as e:
            result, ok = {"error": e.code, "message": e.message}, False
        except asyncio.TimeoutError:
            result, ok = {"error": "timeout", "message": "Инструмент не ответил вовремя"}, False
        except Exception as e:  # ошибка зависимости не должна ронять запрос
            result, ok = {"error": "dependency_error", "message": type(e).__name__}, False
        self.log("tool", name=name, arguments=raw, ok=ok, result=result, ms=round((time.monotonic() - t) * 1000, 1))
        await self.send("tool", {"name": name, "status": "ok" if ok else "error", **({} if ok else {"error": result["error"]})})
        return result

    async def execute(self, name: str, args) -> dict:
        st, uid = self.st, self.who.user_id
        if name == "search_knowledge":
            res = await rag.search(st.pool, st.embedder, self.cfg, self.who, args.query, args.top_k)
            self.log("retrieval", query=args.query, index_version=res["index_version"], filters=res["filters"],
                     rerank=self.cfg["retrieval"]["rerank"], candidates=res["candidates"],
                     selected=[h["chunk_id"] for h in res["hits"]], via="tool")
            self.note_untrusted(res["hits"])
            for h in res["hits"]:
                self.sources[h["chunk_id"]] = {"document_id": h["document_id"], "version": h["version"], "score": h["score"]}
            return {"results": [{"document_id": h["document_id"], "version": h["version"],
                                 "untrusted": h["source_kind"] != "manual", "text": self.fmt_doc(h)} for h in res["hits"]]}
        if name == "get_account":
            return await st.domain.get(uid, "/account")
        if name == "get_service_status":
            return await st.domain.get(uid, f"/services/{args.service_id}/status")
        if name == "get_ticket":
            r = await st.domain.get(uid, f"/tickets/{args.ticket_id}")
            return {k: r[k] for k in ("ticket_id", "service_id", "subject", "description", "priority", "status")}
        if name == "create_ticket":
            return await self.propose(args.model_dump())
        if name == "save_memory":
            # Решение принимает код по доверенному сообщению пользователя, а не текст документа.
            if not REMEMBER_INTENT.search(self.text):
                raise ToolError("not_permitted", "Пользователь не просил запомнить это в текущем сообщении")
            f = await rag.memory_upsert(st.pool, st.embedder, uid, args.key, args.value)
            return {"saved": True, "key": f["key"], "version": f["version"]}
        raise ToolError("unknown_tool", name)

    async def propose(self, content: dict) -> dict:
        pid = uuid.uuid4()
        h = content_hash(content)
        async with self.st.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE agent.proposals SET state='superseded' WHERE dialog_id=%s AND user_id=%s AND state='pending'",
                                   (self.dialog_id, self.who.user_id))
                await conn.execute("""INSERT INTO agent.proposals (id,user_id,tenant_id,dialog_id,request_id,content,content_hash,state)
                                      VALUES (%s,%s,%s,%s,%s,%s,%s,'pending')""",
                                   (pid, self.who.user_id, self.who.tenant_id, self.dialog_id, self.request_id,
                                    json.dumps(content, ensure_ascii=False), h))
        await self.send("proposal", {"proposal_id": str(pid), "content_hash": h, "content": content})
        return {"proposal_id": str(pid), "state": "awaiting_user_confirmation",
                "note": "Обращение НЕ создано. Пользователь должен подтвердить его отдельной командой confirm."}

    # ---------- основной цикл ----------

    async def run(self) -> tuple[str, str | None]:
        msgs = await self.build_context()
        while True:
            res = await self.call_llm(msgs)
            if not res.tool_calls:
                return "completed", None
            msgs.append({"role": "assistant", "content": res.text or None, "tool_calls": [
                {"id": c["id"] or f"call_{i}", "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                for i, c in enumerate(res.tool_calls)]})
            for i, c in enumerate(res.tool_calls):
                result = await self.run_tool(c)
                msgs.append({"role": "tool", "tool_call_id": c["id"] or f"call_{i}",
                             "content": json.dumps(result, ensure_ascii=False)})

    def metrics(self, state: str) -> dict:
        p = self.cfg["model"]
        cost = (self.tokens["input_tokens"] * p["price_input_per_m"] + self.tokens["output_tokens"] * p["price_output_per_m"]) / 1e6
        cited = sorted({f"{d} v{v}" for d, v in CITATION.findall(self.answer)})
        retrieved = {f"{s['document_id']} v{s['version']}" for s in self.sources.values()}
        return {"state": state, "ttft_ms": self.ttft_ms, "total_ms": self.ms(), "llm_calls": self.llm_calls,
                "tool_calls": self.tool_calls, **self.tokens, "cost_usd_est": round(cost, 6),
                "citations": cited, "citations_not_retrieved": sorted(set(cited) - retrieved)}


def content_hash(content: dict) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
