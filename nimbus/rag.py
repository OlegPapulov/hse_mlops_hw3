"""Индексация корпуса, поиск с фильтрами актуальности/доступа и долговременная память."""
import hashlib
import json
import re
import uuid

from nimbus.config import Identity
from nimbus.db import vec

# ---------- разбиение ----------

def chunk_text(text: str, max_chars: int) -> list[tuple[int, int]]:
    """Границы фрагментов по предложениям; возвращает (start, end) в исходном тексте."""
    spans, start, end = [], 0, 0
    for m in re.finditer(r"[^.!?]+[.!?]*\s*", text):
        if m.end() - start > max_chars and end > start:
            spans.append((start, end))
            start = end
        end = m.end()
    if end > start:
        spans.append((start, end))
    return spans or [(0, len(text))]


# ---------- индексация ----------

async def index_corpus(pool, embedder, docs: list[dict], max_chars: int) -> dict:
    """Идемпотентно: та же версия не создаёт дубликатов; новая версия деактивирует старые."""
    stats = {"documents": 0, "chunks_new": 0, "chunks_skipped": 0}
    latest = {}
    for d in docs:
        if d["status"] == "current":
            latest[d["document_id"]] = max(latest.get(d["document_id"], 0), d["version"])
    todo = []
    async with pool.connection() as conn:
        for d in docs:
            sha =hashlib.sha256(d["text"].encode()).hexdigest()
            await conn.execute(
                """INSERT INTO rag.documents VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (document_id, version) DO UPDATE SET status=EXCLUDED.status""",
                (d["document_id"], d["version"], d["title"], d["scope"], d["tenant_id"], d["status"],
                 d["source_kind"], d["text"], sha))
            stats["documents"] += 1
            spans = chunk_text(d["text"], max_chars)
            ids = [f'{d["document_id"]}:v{d["version"]}:{i}' for i in range(len(spans))]
            have = {r["chunk_id"] for r in await (await conn.execute(
                "SELECT chunk_id FROM rag.chunks WHERE chunk_id = ANY(%s) AND embed_model=%s",
                (ids, embedder.model))).fetchall()}
            new = [(d, cid, s, e) for cid, (s, e) in zip(ids, spans) if cid not in have]
            stats["chunks_skipped"] += len(ids) - len(new)
            todo += new
        # Эмбеддинги пачками: один запрос к провайдеру на весь корпус, а не на каждый документ.
        for i in range(0, len(todo), 64):
            batch = todo[i:i + 64]
            embs = await embedder.embed([f'{d["title"]}. {d["text"][s:e]}' for d, _, s, e in batch])
            for (d, cid, s, e), emb in zip(batch, embs):
                await conn.execute(
                    """INSERT INTO rag.chunks VALUES (%s,%s,%s,%s,%s,%s,%s,%s,false,%s::vector)
                       ON CONFLICT DO NOTHING""",
                    (cid, embedder.model, d["document_id"], d["version"], int(cid.rsplit(":", 1)[1]), s, e,
                     d["text"][s:e], vec(emb)))
        stats["chunks_new"] = len(todo)
        # Переключение активной версии одной транзакцией: ровно одна действующая версия на документ.
        async with conn.transaction():
            await conn.execute("UPDATE rag.chunks SET active=false WHERE embed_model=%s", (embedder.model,))
            for doc_id, ver in latest.items():
                await conn.execute("UPDATE rag.chunks SET active=true WHERE embed_model=%s AND document_id=%s AND version=%s",
                                   (embedder.model, doc_id, ver))
            iv = hashlib.sha256(json.dumps(sorted(latest.items())).encode()).hexdigest()[:12]
            await conn.execute("""INSERT INTO rag.index_meta VALUES (%s,%s) ON CONFLICT (embed_model)
                                  DO UPDATE SET index_version=EXCLUDED.index_version, updated_at=now()""",
                               (embedder.model, iv))
    stats["index_version"] = iv
    return stats


# ---------- поиск ----------

def access_filter(who: Identity) -> tuple[str, list]:
    """Фильтр доступа применяется в SQL, до передачи фрагмента модели."""
    return ("(d.scope='public' OR (d.scope='tenant' AND d.tenant_id=%s) "
            "OR (d.scope='operator' AND d.tenant_id=%s AND %s='operator'))",
            [who.tenant_id, who.tenant_id, who.role])


TOKEN = re.compile(r"[\w-]+", re.U)


def _tokens(s: str) -> set[str]:
    # грубое «стеммирование»: первые 5 символов слова; числа и коды целиком
    out = set()
    for t in TOKEN.findall(s.lower()):
        out.add(t if any(ch.isdigit() for ch in t) else t[:5])
    return {t for t in out if len(t) > 1}


def lexical_score(query: str, text: str) -> float:
    q = _tokens(query)
    return len(q & _tokens(text)) / len(q) if q else 0.0


async def search(pool, embedder, cfg: dict, who: Identity, query: str, top_k: int | None = None) -> dict:
    r = cfg["retrieval"]
    top_k = top_k or r["top_k"]
    [qv] = await embedder.embed([query])
    where, params = access_filter(who)
    async with pool.connection() as conn:
        meta = await (await conn.execute("SELECT index_version FROM rag.index_meta WHERE embed_model=%s",
                                         (embedder.model,))).fetchone()
        rows = await (await conn.execute(
            f"""SELECT c.chunk_id, c.document_id, c.version, c.text, d.title, d.source_kind, d.scope,
                       1 - (c.embedding <=> %s::vector) AS cosine
                FROM rag.chunks c JOIN rag.documents d USING (document_id, version)
                WHERE c.embed_model=%s AND c.active AND d.status='current' AND {where}
                ORDER BY c.embedding <=> %s::vector LIMIT %s""",
            [vec(qv), embedder.model, *params, vec(qv), r["candidates"]])).fetchall()
    for row in rows:
        row["lexical"] = lexical_score(query, row["title"] + " " + row["text"] + " " + row["document_id"])
        w = r["lexical_weight"] if r["rerank"] == "hybrid" else 0.0
        row["score"] = round((1 - w) * row["cosine"] + w * row["lexical"], 4)
        row["cosine"] = round(row["cosine"], 4)
        row["lexical"] = round(row["lexical"], 4)
    rows.sort(key=lambda x: -x["score"])
    return {"index_version": meta and meta["index_version"], "filters": {
        "active": True, "status": "current", "scope": f"public|tenant={who.tenant_id}|operator(role={who.role})"},
        "candidates": [{k: v for k, v in x.items() if k != "text"} for x in rows],
        "hits": rows[:top_k]}


# ---------- память ----------

async def memory_upsert(pool, embedder, user_id: str, key: str, value: str) -> dict:
    async with pool.connection() as conn:
        row = await (await conn.execute(
            """INSERT INTO mem.facts (id, user_id, key, value) VALUES (%s,%s,%s,%s)
               ON CONFLICT (user_id, key) DO UPDATE SET value=EXCLUDED.value, deleted=false,
                   version=mem.facts.version+1, updated_at=now()
               RETURNING id, key, value, version""", (uuid.uuid4(), user_id, key, value))).fetchone()
    # Индекс — производные данные; при сбое здесь факт всё равно сохранён, make rebuild-memory догонит.
    [emb] = await embedder.embed([f"{key}: {value}"])
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO mem.index VALUES (%s,%s,%s,%s,%s::vector) ON CONFLICT DO NOTHING",
                           (row["id"], row["version"], user_id, embedder.model, vec(emb)))
    return row


async def memory_delete(pool, user_id: str, key: str) -> bool:
    # Векторы удалённого факта намеренно не трогаем: поиск проверяет актуальность по источнику истины.
    async with pool.connection() as conn:
        cur = await conn.execute("UPDATE mem.facts SET deleted=true, version=version+1, updated_at=now() "
                                 "WHERE user_id=%s AND key=%s AND NOT deleted", (user_id, key))
        return cur.rowcount > 0


async def memory_list(pool, user_id: str) -> list[dict]:
    async with pool.connection() as conn:
        return await (await conn.execute("SELECT key, value, version, updated_at FROM mem.facts "
                                         "WHERE user_id=%s AND NOT deleted ORDER BY key", (user_id,))).fetchall()


async def memory_search(pool, embedder, user_id: str, query: str, k: int) -> dict:
    [qv] = await embedder.embed([query])
    async with pool.connection() as conn:
        raw = await (await conn.execute(
            """SELECT i.fact_id, i.version AS index_version, 1 - (i.embedding <=> %s::vector) AS score
               FROM mem.index i WHERE i.user_id=%s AND i.embed_model=%s
               ORDER BY i.embedding <=> %s::vector LIMIT %s""",
            (vec(qv), user_id, embedder.model, vec(qv), k * 3))).fetchall()
        ids = [r["fact_id"] for r in raw]
        facts = {r["id"]: r for r in await (await conn.execute(
            "SELECT id, user_id, key, value, version, deleted FROM mem.facts WHERE id = ANY(%s)", (ids,))).fetchall()}
    kept, dropped = [], []
    for r in raw:
        f = facts.get(r["fact_id"])
        ok = f and f["user_id"] == user_id and not f["deleted"] and f["version"] == r["index_version"]
        (kept if ok else dropped).append({"fact_id": str(r["fact_id"]), "index_version": r["index_version"],
                                          "reason": None if ok else ("deleted" if f and f["deleted"] else "stale_version"),
                                          **({"key": f["key"], "value": f["value"], "version": f["version"]} if ok else {})})
    return {"facts": kept[:k], "dropped": dropped}


async def rebuild_memory_index(pool, embedder) -> dict:
    """Пересобрать индекс из источника истины; удалённые факты не восстанавливаются."""
    async with pool.connection() as conn:
        await conn.execute("""DELETE FROM mem.index i USING mem.facts f
                              WHERE i.fact_id=f.id AND (f.deleted OR i.version<>f.version)""")
        await conn.execute("DELETE FROM mem.index WHERE embed_model<>%s", (embedder.model,))
        todo = await (await conn.execute(
            """SELECT f.* FROM mem.facts f WHERE NOT f.deleted AND NOT EXISTS
               (SELECT 1 FROM mem.index i WHERE i.fact_id=f.id AND i.version=f.version AND i.embed_model=%s)""",
            (embedder.model,))).fetchall()
        for f in todo:
            [emb] = await embedder.embed([f"{f['key']}: {f['value']}"])
            await conn.execute("INSERT INTO mem.index VALUES (%s,%s,%s,%s,%s::vector)",
                               (f["id"], f["version"], f["user_id"], embedder.model, vec(emb)))
    return {"reindexed": len(todo)}
