"""Сводка полных прогонов golden v3 или дополнительных формулировок на одном снимке OData."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

from agent.evaluation import read_cases, summarize


GOLDEN = Path(__file__).resolve().parents[1] / "evals/onec/golden-v3.jsonl"
ACCEPTANCE = GOLDEN.with_name("acceptance-v3.jsonl")


def read_run(folder, cases, reference):
    manifest = json.loads((folder / "manifest.json").read_bytes())
    summary = json.loads((folder / "summary.json").read_bytes())
    count = len(cases) * manifest["repeat"]
    if (count < 1 or summary["complete"] is not True or summary["planned_cases"] != count
            or summary["cases"] != count):
        raise ValueError("Нужен завершённый прогон всего набора v3.")
    if (manifest["backend"] != "onec_replay" or manifest["dataset_hash_kind"] != "pages"
            or not re.fullmatch("[0-9a-f]{64}", manifest["dataset_hash"])):
        raise ValueError("Для сравнения нужен снимок страниц OData. Хеша каталога недостаточно.")
    if (manifest["reference"] != reference or not manifest["allow_demo_metrics"]
            or hashlib.sha256((folder / "cases.jsonl").read_bytes()).hexdigest() != manifest["cases_hash"]
            or [c.model_dump(mode="json") for c in read_cases(folder / "cases.jsonl")] != list(cases.values())):
        raise ValueError("Набор, эталоны или хеш вопросов отличаются от выбранной выборки v3.")
    pending = {(cid, f"{cid}#{i + 1}") for cid in cases for i in range(manifest["repeat"])}
    rows = []
    with (folder / "results.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            key = row["case_id"], row["run_key"]
            if key not in pending or {**row["input"], "expect": row["expected"]} != cases[key[0]]:
                raise ValueError("В результатах дублируется или изменён сценарий.")
            pending.remove(key)
            grade = row["grade"]
            if not grade["checks"] or grade["passed"] is not all(grade["checks"].values()):
                raise ValueError("Итог сценария расходится с проверками.")
            result = row["result"]
            rows.append({"case_id": key[0], "run_key": key[1], "grade": grade,
                         "result": {k: result[k] for k in ("elapsed_seconds", "cost_usd", "usage", "status")}})
    if pending or sum(r["grade"]["passed"] for r in rows) != summary["passed"]:
        raise ValueError("Сводка не совпадает с результатами отдельных сценариев.")
    return manifest, rows


def aggregate(folder, cases, reference, splits):
    runs = [folder] if (folder / "manifest.json").exists() else sorted(folder.glob("seed*/"))
    if not runs:
        raise ValueError("Укажите папку прогона или папку с повторами seed*.")
    rows, seeds, versions, sources = [], [], set(), set()
    for path in runs:
        manifest, trial = read_run(path, cases, reference)
        provider = dict(manifest["provider"])
        seeds.extend([provider.pop("seed")] * manifest["repeat"])
        sources.add((manifest["cases_hash"], manifest["dataset_hash"], json.dumps(provider, sort_keys=True),
                     manifest["timeout_seconds"], json.dumps(manifest.get("packages", {}), sort_keys=True)))
        versions.add((manifest["code_hash"], json.dumps(manifest["agent"], sort_keys=True)))
        rows.extend(trial)
    if len(versions) != 1 or len(sources) != 1:
        raise ValueError("Повторы используют разные версии кода, снимки, вопросы или настройки.")
    stats = summarize(rows)
    failures = Counter(r["case_id"] for r in rows if not r["grade"]["passed"])
    completed = [r for r in rows if r["result"]["status"] == "completed"]

    def groups(labels):
        result = {}
        for row in rows:
            for label in labels(row["case_id"]):
                group = result.setdefault(label, {"passed": 0, "cases": 0})
                group["cases"] += 1
                group["passed"] += row["grade"]["passed"]
        return result

    return sources.pop(), {
        **{k: stats[k] for k in ("cases", "passed", "pass_rate", "cost_usd", "cost_coverage", "p95_seconds")},
        "seeds": seeds, "repetitions": len(seeds), "unique_cases": len(cases),
        "stable_cases": len(cases) - len(failures),
        "wrong_completed": sum(not r["grade"]["passed"] for r in completed),
        "unexpected_completed": sum(cases[r["case_id"]]["expect"]["status"] != "completed" for r in completed),
        "by_split": groups(lambda cid: [splits[cid]["split"]]),
        "by_status": groups(lambda cid: [cases[cid]["expect"]["status"]]),
        "by_operation": groups(lambda cid: sorted(set(cases[cid]["expect"]["tools"]))),
    }


def report(before, after=None, *, acceptance=False):
    dataset = ACCEPTANCE if acceptance else GOLDEN
    cases = {c.id: c.model_dump(mode="json") for c in read_cases(dataset)}
    reference = json.loads(dataset.with_suffix(".meta.json").read_bytes())
    if hashlib.sha256(dataset.read_bytes()).hexdigest() != reference["cases_file_sha256"]:
        raise ValueError("Проверьте хеш вопросов v3.")
    if acceptance:
        if (reference["version"] != "onec-acceptance-v3" or reference["references"].keys() != cases.keys()
                or hashlib.sha256(GOLDEN.read_bytes()).hexdigest() != reference["source_sha256"]):
            raise ValueError("Проверьте соответствие дополнительных вопросов исходному набору v3.")
        splits = {key: {"split": "acceptance"} for key in cases}
    else:
        split_bytes = GOLDEN.with_suffix(".splits.json").read_bytes()
        splits = json.loads(split_bytes)
        if (reference["version"] != "onec-golden-v3" or splits.keys() != cases.keys()
                or hashlib.sha256(split_bytes).hexdigest() != reference["splits_file_sha256"]):
            raise ValueError("Проверьте разбиение golden v3.")
    source, first = aggregate(before, cases, reference, splits)
    if after is None:
        return first
    other, second = aggregate(after, cases, reference, splits)
    if source != other or sorted(first["seeds"]) != sorted(second["seeds"]):
        raise ValueError("Для сравнения нужны одинаковые вопросы, снимок, пакеты, параметры модели и seed.")
    return {"before": first, "after": second, "change_pp": round(100 * (second["pass_rate"] - first["pass_rate"]), 2)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--acceptance", action="store_true", help="Отдельный набор из 16 переформулировок")
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path, nargs="?")
    args = parser.parse_args()
    try:
        print(json.dumps(report(args.before, args.after, acceptance=args.acceptance), indent=2, allow_nan=False))
    except (OSError, KeyError, TypeError, ArithmeticError, ValueError):
        parser.error("Нужны полные сопоставимые результаты golden v3 и проверенные хеши снимка и вопросов.")
