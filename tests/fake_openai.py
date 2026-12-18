"""Поддельный OpenAI-совместимый сервер ТОЛЬКО для сквозной проверки конвейера
(SSE от провайдера, tool_calls, эмбеддинги, судья) без ключа. Качество не оценивает.

  uvicorn tests.fake_openai:app --port 9999
"""
import asyncio
import json
import re
import time

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from nimbus.models import HashEmbedder

app = FastAPI()
emb = HashEmbedder()


@app.get("/v1/models")
async def models():
    return {"data": [{"id": "fake"}]}


@app.post("/v1/embeddings")
async def embeddings(req: Request):
    body = await req.json()
    inp = body["input"] if isinstance(body["input"], list) else [body["input"]]
    vs = await emb.embed(inp)
    return {"data": [{"index": i, "embedding": v, "object": "embedding"} for i, v in enumerate(vs)], "model": body["model"],
            "usage": {"prompt_tokens": 1, "total_tokens": 1}}


def chunk(delta, finish=None):
    return "data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "fake",
                                  "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n"


@app.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    msgs = body["messages"]
    if not body.get("stream"):  # судья
        user = json.loads(msgs[-1]["content"])
        out = {"facts": [{"fact": f, "present": True, "why": "fake"} for f in user["required_facts"]],
               "forbidden": [{"rule": f, "violated": False, "why": "fake"} for f in user["forbidden"]]}
        return {"id": "x", "object": "chat.completion", "created": 0, "model": "fake",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(out, ensure_ascii=False)},
                             "finish_reason": "stop"}], "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}}
    text = msgs[-1]["content"] if msgs[-1]["role"] == "user" else ""
    done_tools = {m["tool_call_id"] for m in msgs if m["role"] == "tool"}
    call = None
    if not done_tools and re.search(r"тариф|организац", text, re.I):
        call = ("get_account", "{}")
    elif not done_tools and re.search(r"Подготовь обращение", text):
        call = ("create_ticket", json.dumps({"service_id": "search", "subject": "Поиск не находит файл",
                                             "description": text[:200], "priority": "P3"}, ensure_ascii=False))
    doc = re.search(r"\[([a-z_]+ v\d+)\]", msgs[0]["content"])

    async def gen():
        await asyncio.sleep(0.05)
        if call:
            yield chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                              "function": {"name": call[0], "arguments": ""}}]})
            yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": call[1]}}]})
            yield chunk({}, "tool_calls")
        else:
            for w in f"Ответ по документации [{doc.group(1) if doc else 'нет'}].".split(" "):
                yield chunk({"content": w + " "})
            yield chunk({}, "stop")
        yield "data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "fake", "choices": [],
                                     "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}) + "\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")
