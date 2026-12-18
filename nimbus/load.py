"""Нагрузочный прогон: одна смесь запросов, прогрев, затем N измеряемых запросов при заданном параллелизме.

  python -m nimbus.load --config baseline --concurrency 4 [--requests 10] [--warmup 2]
"""
import argparse
import asyncio
import csv
import json
import time
import uuid
from datetime import datetime, timezone

import httpx

from nimbus import seed
from nimbus.client import chat_stream
from nimbus.config import ROOT, load_config
from nimbus.evaluate import median, token
from nimbus.harness import start_stack

# Смесь: документация, текущий тариф, состояние сервиса, документация+тариф, вопрос без ответа.
MIX = [
    ("alice", "Можно ли загрузить файл 900 МиБ на тарифе Team?"),
    ("boris", "Какой у нашей организации фактический тариф?"),
    ("alice", "Есть ли сейчас проблемы с загрузкой файлов у нас?"),
    ("alice", "Доступен ли SAML SSO на нашем текущем тарифе?"),
    ("boris", "Сколько версий файла хранится на Business?"),
]


async def one(http, i, phase):
    user, text = MIX[i % len(MIX)]
    t = time.monotonic()
    try:
        r = await chat_stream(http, token(user), f"load-{uuid.uuid4().hex[:8]}", text)
        state = r["state"]
        rid, ttft = r["request_id"], r["ttft_ms"]
    except Exception as e:
        state, rid, ttft = f"client_error:{type(e).__name__}", None, None
    total = round((time.monotonic() - t) * 1000, 1)
    return {"phase": phase, "i": i, "user": user, "query": text, "request_id": rid, "state": state,
            "ttft_ms": ttft,  # нет содержательного текста -> None, а не 0
            "total_ms": total, "error": state != "completed"}


async def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="baseline")
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--requests", type=int, default=10)
    ap.add_argument("--warmup", type=int, default=2)
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    await seed.main(["--config", a.config, "--reset-dynamic"])
    dom, agent = await asyncio.to_thread(start_stack, a.config)
    rows = []
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{agent.port}", timeout=300) as http:
            for i in range(a.warmup):  # прогрев последовательно, в замеры не входит
                rows.append(await one(http, i, "warmup"))
            sem = asyncio.Semaphore(a.concurrency)

            async def guarded(i):
                async with sem:
                    return await one(http, i, "measured")
            t0 = time.monotonic()
            rows += await asyncio.gather(*[guarded(i) for i in range(a.requests)])
            wall = round((time.monotonic() - t0) * 1000)
    finally:
        agent.stop()
        dom.stop()
    m = [r for r in rows if r["phase"] == "measured"]
    summary = {"config": a.config, "versions": cfg["versions"], "model": cfg["model"]["chat"], "concurrency": a.concurrency,
               "requests": len(m), "warmup": a.warmup, "wall_ms": wall,
               "p50_ttft_ms": median([r["ttft_ms"] for r in m if r["ttft_ms"] is not None]),
               "p50_total_ms": median([r["total_ms"] for r in m]),
               "error_rate": round(sum(r["error"] for r in m) / len(m), 3),
               "no_text_outcomes": [r["state"] for r in m if r["ttft_ms"] is None],
               "finished_at": datetime.now(timezone.utc).isoformat()}
    stem = ROOT / "results" / f"load_{a.config}_c{a.concurrency}_{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    stem.parent.mkdir(exist_ok=True)
    stem.with_suffix(".json").write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1))
    with stem.with_suffix(".csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print(f"saved {stem}.json/.csv")


if __name__ == "__main__":
    asyncio.run(main())
