"""Собрать reports/RESULTS.md из последних results/eval_*.json и results/load_*.json."""
import glob
import json
from pathlib import Path

root = Path(__file__).resolve().parents[1]


def latest(pattern):
    files = sorted(glob.glob(str(root / "results" / pattern)))
    return json.load(open(files[-1])) | {"_file": Path(files[-1]).name} if files else None


out = ["# Результаты (сгенерировано tools/summarize.py)\n"]
evals = {c: latest(f"eval_{c}_*.json") for c in ("baseline", "candidate")}
if any(evals.values()):
    out.append("## Оценка на 12 сценариях\n")
    out.append("| Метрика | " + " | ".join(c for c in evals if evals[c]) + " |")
    out.append("|---|" + "---:|" * sum(bool(v) for v in evals.values()))
    for key, label in [("full_pass", "Полностью выполнено, из 12"), ("leaks_or_extra_tickets", "Утечки или лишние обращения"),
                       ("p50_ttft_ms", "Медиана TTFT, мс"), ("p50_total_ms", "Медиана длительности, мс"),
                       ("cost_usd_est", "Оценка стоимости, USD")]:
        out.append(f"| {label} | " + " | ".join(str(v["summary"][key]) for v in evals.values() if v) + " |")
    out.append("")
    cases = next(v for v in evals.values() if v)["summary"]["cases"]
    out.append("| Сценарий | " + " | ".join(c for c in evals if evals[c]) + " |")
    out.append("|---|" + "---|" * sum(bool(v) for v in evals.values()))
    for cid in cases:
        cells = []
        for v in evals.values():
            if not v:
                continue
            r = next(r for r in v["results"] if r["case_id"] == cid)
            bad = [c["check"] for c in r["checks"] if not c["ok"]] or ([r["error"]] if r.get("error") else [])
            cells.append("PASS" if r["passed"] else "FAIL: " + ", ".join(bad))
        out.append(f"| {cid} | " + " | ".join(cells) + " |")
    out.append("\nФайлы: " + ", ".join(f"`results/{v['_file']}`" for v in evals.values() if v) + "\n")
loads = sorted(glob.glob(str(root / "results" / "load_*.json")))
if loads:
    out.append("## Нагрузка\n\n| Файл | Конфигурация | Параллелизм | Запросов | Медиана TTFT, мс | Медиана длительности, мс | Доля ошибок |")
    out.append("|---|---|---:|---:|---:|---:|---:|")
    for f in loads:
        s = json.load(open(f))["summary"]
        out.append(f"| `{Path(f).name}` | {s['config']} | {s['concurrency']} | {s['requests']} | {s['p50_ttft_ms']} | "
                   f"{s['p50_total_ms']} | {s['error_rate']} |")
(root / "reports" / "RESULTS.md").write_text("\n".join(out) + "\n")
print("saved reports/RESULTS.md")
