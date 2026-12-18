"""Экспорт трасс.

  python -m nimbus.traces --request REQUEST_ID [--out reports/traces/x.json]     # из БД
  python -m nimbus.traces --eval results/eval_baseline_*.json --case eval-17 --out reports/traces/x.json
"""
import argparse
import asyncio
import json
import os

import psycopg
from psycopg.rows import dict_row

from nimbus.agent import redact


async def from_db(rid):
    async with await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as c:
        return await (await c.execute(
            "SELECT id, user_id, input_text, state, reason, answer, config_version, versions, metrics, trace, created_at, finished_at "
            "FROM agent.requests WHERE id=%s", (rid,))).fetchone()


def from_eval(path, case_id):
    data = json.load(open(path))
    r = next(r for r in data["results"] if r["case_id"] == case_id)
    return {"case_id": case_id, "versions": data["summary"]["versions"], "model": data["summary"]["model"],
            "steps": r["steps"], "checks": r["checks"], "traces": r.get("traces", {})}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--request")
    ap.add_argument("--eval")
    ap.add_argument("--case")
    ap.add_argument("--out")
    a = ap.parse_args()
    doc = await from_db(a.request) if a.request else from_eval(a.eval, a.case)
    text = json.dumps(redact(doc), ensure_ascii=False, indent=1, default=str)
    if a.out:
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        open(a.out, "w").write(text)
        print(f"saved {a.out}")
    else:
        print(text)


if __name__ == "__main__":
    asyncio.run(main())
