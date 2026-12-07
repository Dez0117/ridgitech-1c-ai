"""Regrade both versions using the same canonical labels, including charts and verification."""
import argparse
import json
from pathlib import Path

from agent.evaluation import grade, read_cases, summarize
from agent.models import AgentResult


def analyze(folder, cases, splits):
    runs = []
    seeds = set()
    for path in sorted(folder.glob("seed*/results.jsonl")):
        manifest = json.loads((path.parent / "manifest.json").read_text())
        seed = manifest["provider"]["seed"]
        if seed in seeds:
            raise ValueError("Повтор seed в одной версии")
        seeds.add(seed)
        rows = [json.loads(line) for line in path.read_text().splitlines() if line]
        if len(rows) != len(cases) or {r["case_id"] for r in rows} != set(cases):
            raise ValueError("Прогон неполный или использует другой набор вопросов")
        for row in rows:
            case = cases[row["case_id"]]
            for key in ["question", "current_date", "selected_organization_id", "history"]:
                if row["input"][key] != case.model_dump(mode="json")[key]:
                    raise ValueError("Различаются входные параметры")
            row["grade"] = grade(AgentResult.model_validate(row["result"]), case.expect)
            row["seed"] = seed
        runs.append((manifest, rows))
    if len(runs) != 3:
        raise ValueError("Для оценки нужны три завершённых прогона")
    if len({manifest["dataset_hash"] for manifest, rows in runs}) != 1:
        raise ValueError("Данные различаются между повторами")
    if len({manifest["code_hash"] for manifest, rows in runs}) != 1:
        raise ValueError("Код различается между повторами")
    if len({json.dumps({k: v for k, v in manifest["provider"].items() if k != "seed"}, sort_keys=True)
            for manifest, rows in runs}) != 1:
        raise ValueError("Параметры модели различаются между повторами")
    all_rows = [row for manifest, rows in runs for row in rows]
    by_case = {cid: [row["grade"]["passed"] for row in all_rows if row["case_id"] == cid] for cid in cases}
    group = {}
    for name in ["dev", "heldout"]:
        rows = [r for r in all_rows if splits[r["case_id"]]["split"] == name]
        group[name] = summarize(rows)
    for name, select in {
        "numeric": lambda c: c.expect.status == "completed",
        "clarification": lambda c: c.expect.status == "needs_clarification",
        "rejection": lambda c: c.expect.status == "failed",
        "charts": lambda c: c.expect.chart_type is not None,
        "verification": lambda c: c.expect.verified is True,
    }.items():
        group[name] = summarize([r for r in all_rows if select(cases[r["case_id"]])])
    numeric = [r for r in all_rows if cases[r["case_id"]].expect.status == "completed"]
    financial_keys = {"status", "tools", "totals", "rows", "comparison", "units", "source_rows", "provenance"}
    financially_correct = sum(all(ok for key, ok in row["grade"]["checks"].items()
                                 if key in financial_keys or key.startswith("arguments_")) for row in numeric)
    return {"summary": summarize(all_rows), "groups": group,
            "financial": {"cases": len(numeric), "passed": financially_correct},
            "stable_cases": sum(all(outcomes) for outcomes in by_case.values()),
            "unstable_cases": [cid for cid, outcomes in by_case.items() if any(outcomes) and not all(outcomes)],
            "outcomes": by_case, "model_calls": sum(row["result"]["model_calls"] for row in all_rows),
            "runs": [{"seed": manifest["provider"]["seed"], "code_hash": manifest["code_hash"],
                      "summary": summarize(rows)} for manifest, rows in runs],
            "failure_details": [{"case_id": r["case_id"], "seed": r["seed"],
                                 "checks": [k for k, v in r["grade"]["checks"].items() if not v],
                                 "status": r["result"]["status"], "message": r["result"]["message"][:400]}
                                for r in all_rows if not r["grade"]["passed"]],
            "infrastructure_errors": [r["case_id"] + ":" + str(r["seed"]) for r in all_rows
                if (r["result"].get("error") or {}).get("code") in {"MODEL_API_ERROR", "TIMEOUT", "API_UNAVAILABLE"}],
            "snapshots": sorted({manifest["dataset_hash"] for manifest, rows in runs}),
            "providers": [manifest["provider"] for manifest, rows in runs]}


def main(args):
    cases = {case.id: case for case in read_cases(args.cases)}
    splits = json.loads(args.splits.read_text())
    before, after = analyze(args.before, cases, splits), analyze(args.after, cases, splits)
    if before["snapshots"] != after["snapshots"] or before["providers"] != after["providers"]:
        raise ValueError("Версии используют разные данные или параметры модели")
    report = {"before": before, "after": after,
              "note": "Один фиксированный снимок; три разных seed. Открытый dev и отдельно оценённый heldout. Финансовая методика пока не согласована заказчиком."}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    lines = ["# Сравнение качества агента v2", "", report["note"], "",
             "| Показатель | До | После |", "|---|---:|---:|"]
    for label, left, right in [
        ("Успешные сценарии по всем проверкам", str(before['summary']['passed'])+'/'+str(before['summary']['cases']), str(after['summary']['passed'])+'/'+str(after['summary']['cases'])),
        ("Доля успешных, %", round(before['summary']['pass_rate']*100, 1), round(after['summary']['pass_rate']*100, 1)),
        ("Точные числовые ответы без требований графика/верификации", str(before['financial']['passed'])+'/'+str(before['financial']['cases']), str(after['financial']['passed'])+'/'+str(after['financial']['cases'])),
        ("Сценарии, пройденные 3 из 3 раз", before['stable_cases'], after['stable_cases']),
        ("Вызовы модели", before['model_calls'], after['model_calls']),
        ("Среднее время, с", round(before['summary']['mean_seconds'], 2), round(after['summary']['mean_seconds'], 2)),
        ("p95, с", round(before['summary']['p95_seconds'], 2), round(after['summary']['p95_seconds'], 2)),
        ("Токены входа", before['summary']['input_tokens'], after['summary']['input_tokens']),
        ("Токены выхода", before['summary']['output_tokens'], after['summary']['output_tokens']),
        ("Стоимость USD", before['summary']['cost_usd'], after['summary']['cost_usd']),
        ("Доля запросов с известной стоимостью, %", round(before['summary']['cost_coverage']*100, 1), round(after['summary']['cost_coverage']*100, 1))]:
        lines.append(f"| {label} | {left} | {right} |")
    lines += ["", "## По типам сценариев", "", "| Группа | До | После |", "|---|---:|---:|"]
    for key, label in [("numeric", "Числовые сценарии со всеми требованиями"), ("clarification", "Уточнения"),
                       ("rejection", "Отказы и проверка доступа"), ("charts", "Расчётные сценарии с графиками"),
                       ("verification", "Явная перепроверка")]:
        left, right = before['groups'][key], after['groups'][key]
        lines.append(f"| {label} | {left['passed']}/{left['cases']} | {right['passed']}/{right['cases']} |")
    lines += ["", "## Повторы", "", "| Seed | До | После |", "|---|---:|---:|"]
    for left, right in zip(before['runs'], after['runs']):
        lines.append(f"| {left['seed']} | {left['summary']['passed']}/{left['summary']['cases']} | {right['summary']['passed']}/{right['summary']['cases']} |")
    lines += ["", "## Отдельная проверка отложенной выборки", "",
              f"До: {before['groups']['heldout']['passed']}/{before['groups']['heldout']['cases']}; после: {after['groups']['heldout']['passed']}/{after['groups']['heldout']['cases']}.",
              "", "## Нестабильные сценарии", "", "До: " + ", ".join(before['unstable_cases']), "После: " + ", ".join(after['unstable_cases']),
              "", "## Ошибки инфраструктуры", "", "До: " + str(before['infrastructure_errors']), "После: " + str(after['infrastructure_errors']),
              "", "Общая оценка включает уточнения и корректные отказы; она не равна покрытию бизнес-требований. Графики оцениваются отдельно от точности чисел."]
    lines += ["", "## Непройденные проверки улучшенной версии", "", "| Сценарий | Seed | Проверки | Ответ |", "|---|---:|---|---|"]
    for failure in after['failure_details']:
        message = failure['message'].replace('|', '\\|').replace('\n', ' ')
        lines.append(f"| {failure['case_id']} | {failure['seed']} | {', '.join(failure['checks'])} | {message} |")
    lines += ["", "## Условия", "",
              "72 одинаковых вопроса, три seed (42/43/44), один снимок. Эталоны и оценщик одинаковы для обеих версий.",
              "Модель: `" + before['providers'][0]['model'] + "`. Параметры модели и хеши кода сохранены в JSON-отчёте.",
              "Задержка измерена через OpenRouter на replay; она не описывает скорость живой 1С или будущей on-prem модели.",
              "Стоимость суммирует известные значения usage; покрытие приведено в таблице. У baseline три отказа доступа до вызова модели имеют неизвестную стоимость в старом формате."]
    args.out.with_suffix(".md").write_text("\n".join(lines) + "\n")
    print(json.dumps({"before": before['summary']['pass_rate'], "after": after['summary']['pass_rate']}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--after", type=Path, required=True)
    parser.add_argument("--cases", type=Path, default=Path("evals/onec/golden-v2.jsonl"))
    parser.add_argument("--splits", type=Path, default=Path("evals/onec/golden-v2.splits.json"))
    parser.add_argument("--out", type=Path, default=Path("evals/onec/quality-v2-report"))
    try:
        main(parser.parse_args())
    except (ValueError, OSError) as exc:
        parser.exit(2, str(exc) + "\n")
