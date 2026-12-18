"""Загрузка выданных данных.  python -m nimbus.seed [--reset-dynamic] [--rebuild-memory]

Повторный запуск идемпотентен: справочники приводятся к исходным значениям,
исходные обращения не дублируются, созданные через API обращения сохраняются.
"""
import argparse
import asyncio
import json

from nimbus import rag
from nimbus.config import ROOT, load_config
from nimbus.db import init_schema, open_pool
from nimbus.models import make_embedder


def read_jsonl(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


async def seed_domain(pool, state: dict) -> dict:
    async with pool.connection() as conn:
        async with conn.transaction():
            for i in state["identities"]:
                await conn.execute("""INSERT INTO domain.identities VALUES (%(user_id)s,%(tenant_id)s,%(role)s)
                    ON CONFLICT (user_id) DO UPDATE SET tenant_id=EXCLUDED.tenant_id, role=EXCLUDED.role""", i)
            for a in state["accounts"]:
                await conn.execute("""INSERT INTO domain.accounts VALUES (%(tenant_id)s,%(name)s,%(plan)s,%(region)s,
                    %(storage_used_gib)s,%(storage_limit_gib)s) ON CONFLICT (tenant_id) DO UPDATE SET name=EXCLUDED.name,
                    plan=EXCLUDED.plan, region=EXCLUDED.region, storage_used_gib=EXCLUDED.storage_used_gib,
                    storage_limit_gib=EXCLUDED.storage_limit_gib""", a)
            for s in state["service_statuses"]:
                await conn.execute("""INSERT INTO domain.service_statuses VALUES (%(service_id)s,%(region)s,%(status)s,
                    %(incident_id)s,%(description)s) ON CONFLICT (service_id, region) DO UPDATE SET status=EXCLUDED.status,
                    incident_id=EXCLUDED.incident_id, description=EXCLUDED.description""", s)
            for t in state["tickets"]:
                await conn.execute("""INSERT INTO domain.tickets (ticket_id,user_id,tenant_id,service_id,subject,description,
                    priority,status,seeded) VALUES (%(ticket_id)s,%(user_id)s,%(tenant_id)s,%(service_id)s,%(subject)s,
                    %(description)s,%(priority)s,%(status)s,true) ON CONFLICT (ticket_id) DO NOTHING""", t)
            n = await (await conn.execute("SELECT count(*) FILTER (WHERE seeded) AS seeded, count(*) FILTER (WHERE NOT seeded) AS created "
                                          "FROM domain.tickets")).fetchone()
    return {"identities": len(state["identities"]), "accounts": len(state["accounts"]),
            "statuses": len(state["service_statuses"]), "tickets_seeded": n["seeded"], "tickets_created_kept": n["created"]}


async def reset_dynamic(pool):
    """Исходное состояние сценария: только для eval/test-БД."""
    async with pool.connection() as conn:
        await conn.execute("TRUNCATE agent.messages, agent.proposals, agent.requests, agent.dialogs, mem.index, mem.facts")
        await conn.execute("DELETE FROM domain.tickets WHERE NOT seeded")


async def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--knowledge", default=str(ROOT / "data" / "knowledge.jsonl"))
    ap.add_argument("--reset-dynamic", action="store_true")
    ap.add_argument("--rebuild-memory", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    emb = make_embedder(cfg)
    pool = await open_pool()
    try:
        await init_schema(pool)
        if a.rebuild_memory:
            print(json.dumps({"memory": await rag.rebuild_memory_index(pool, emb)}))
            return
        if a.reset_dynamic:
            await reset_dynamic(pool)
        from pathlib import Path
        dom = await seed_domain(pool, json.loads((ROOT / "data" / "service_state.json").read_text()))
        idx = await rag.index_corpus(pool, emb, read_jsonl(Path(a.knowledge)), cfg["retrieval"]["chunk_max_chars"])
        print(json.dumps({"domain": dom, "index": idx, "embed_model": emb.model}, ensure_ascii=False))
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
