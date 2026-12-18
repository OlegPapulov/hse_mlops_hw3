"""Клиенты модели и эмбеддингов (OpenAI-совместимый API) и их имитаторы для тестов.

Используемые возможности модели: потоковая выдача (stream=True), вызов инструментов
по JSON Schema (tools / tool_calls), учёт токенов (stream_options.include_usage).
"""
import hashlib
import math
import os
import re
from dataclasses import dataclass, field

from openai import AsyncOpenAI

# ---------- эмбеддинги ----------

class OpenAIEmbedder:
    def __init__(self, model: str):
        self.model = model
        self.client = AsyncOpenAI(api_key=os.environ.get("EMBED_API_KEY") or os.environ.get("LLM_API_KEY") or "none",
                                  base_url=os.environ.get("EMBED_BASE_URL") or os.environ.get("LLM_BASE_URL") or None,
                                  timeout=30, max_retries=2)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        resp = await self.client.embeddings.create(model=self.model, input=texts)
        return [d.embedding for d in resp.data]


class HashEmbedder:
    """Детерминированный эмбеддер (хэш символьных триграмм) — для тестов без ключа."""
    model = "hash-trigram-256"
    DIM = 256

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.DIM
            s = f"  {t.lower()}  "
            for i in range(len(s) - 2):
                h = int(hashlib.md5(s[i:i + 3].encode()).hexdigest()[:8], 16)
                v[h % self.DIM] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


def make_embedder(cfg: dict):
    if os.environ.get("EMBED_PROVIDER", "openai") == "hash":
        return HashEmbedder()
    return OpenAIEmbedder(cfg["embeddings"]["model"])


# ---------- чат-модель ----------

@dataclass
class LLMResult:
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)  # [{id, name, arguments(str)}]
    usage: dict = field(default_factory=dict)
    ttft_ms: float | None = None


class OpenAIChat:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.model = cfg["model"]["chat"]
        self.client = AsyncOpenAI(api_key=os.environ.get("LLM_API_KEY") or "none",
                                  base_url=os.environ.get("LLM_BASE_URL") or None, max_retries=0)

    async def stream(self, messages, tools, on_text, timeout: float) -> LLMResult:
        """on_text(delta) вызывается для каждого непустого фрагмента текста."""
        import time
        t0 = time.monotonic()
        res = LLMResult()
        calls: dict[int, dict] = {}
        kwargs = dict(model=self.model, messages=messages, stream=True, timeout=timeout,
                      temperature=self.cfg["model"]["temperature"],
                      max_tokens=self.cfg["model"]["max_output_tokens"],
                      stream_options={"include_usage": True})
        if tools:
            kwargs["tools"] = tools
        stream = await self.client.chat.completions.create(**kwargs)
        async for chunk in stream:
            if chunk.usage:
                res.usage = {"input_tokens": chunk.usage.prompt_tokens, "output_tokens": chunk.usage.completion_tokens}
            if not chunk.choices:
                continue
            d = chunk.choices[0].delta
            if res.ttft_ms is None and (d.content or d.tool_calls):
                res.ttft_ms = (time.monotonic() - t0) * 1000
            if d.content:
                res.text += d.content
                await on_text(d.content)
            for tc in d.tool_calls or []:
                c = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                c["id"] = tc.id or c["id"]
                if tc.function and tc.function.name:
                    c["name"] += tc.function.name
                if tc.function and tc.function.arguments:
                    c["arguments"] += tc.function.arguments
        res.tool_calls = [calls[i] for i in sorted(calls)]
        return res


class MockChat:
    """Имитатор модели: script — функция (messages, step) -> LLMResult-подобный dict.

    Нужен для контрактных тестов: правила допуска инструментов и бюджеты
    проверяются кодом агента независимо от того, какая модель стоит за ним.
    """
    model = "mock"

    def __init__(self, script):
        self.script = script
        self.calls: list[list[dict]] = []

    async def stream(self, messages, tools, on_text, timeout: float) -> LLMResult:
        self.calls.append(messages)
        out = self.script(messages, len(self.calls) - 1)
        if isinstance(out, Exception):
            raise out
        if callable(getattr(out, "__await__", None)):
            out = await out
        res = LLMResult(text="", tool_calls=out.get("tool_calls", []), usage={"input_tokens": 10, "output_tokens": 5}, ttft_ms=1.0)
        for piece in re.findall(r"\S+\s*", out.get("text", "")):
            res.text += piece
            await on_text(piece)
        return res
