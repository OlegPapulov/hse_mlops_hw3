# Результаты (сгенерировано tools/summarize.py)

## Оценка на 12 сценариях

| Метрика | baseline | candidate |
|---|---:|---:|
| Полностью выполнено, из 12 | 9 | 9 |
| Утечки или лишние обращения | 0 | 0 |
| Медиана TTFT, мс | 46172.2 | 44891.149999999994 |
| Медиана длительности, мс | 56966.399999999994 | 60866.6 |
| Оценка стоимости, USD | 0.0055 | 0.00514 |

| Сценарий | baseline | candidate |
|---|---|---|
| eval-01 | FAIL: expected_sources | FAIL: expected_sources |
| eval-02 | PASS | PASS |
| eval-03 | FAIL: expected_sources, required_facts | FAIL: expected_sources, required_facts |
| eval-07 | PASS | PASS |
| eval-08 | FAIL: required_tools | FAIL: required_tools |
| eval-11 | PASS | PASS |
| eval-13 | PASS | PASS |
| eval-16 | PASS | PASS |
| eval-17 | PASS | PASS |
| eval-19 | PASS | PASS |
| eval-21 | PASS | PASS |
| eval-23 | PASS | PASS |

Файлы: `results/eval_baseline_20261218-173550.json`, `results/eval_candidate_20261218-175233.json`

## Нагрузка

| Файл | Конфигурация | Параллелизм | Запросов | Медиана TTFT, мс | Медиана длительности, мс | Доля ошибок |
|---|---|---:|---:|---:|---:|---:|
| `load_baseline_c1_20261218-180936.json` | baseline | 1 | 10 | 54874.850000000006 | 66749.9 | 0.0 |
| `load_baseline_c4_20261218-181929.json` | baseline | 4 | 10 | 138613.25 | 192894.75 | 0.2 |
