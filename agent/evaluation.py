import hashlib
import asyncio
import json
import math
import re
import statistics
import subprocess
import time
from dataclasses import replace
from datetime import date, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, ConfigDict, Field

from services.onec_data.models import BALANCE_METRICS, BALANCE_REGISTERS, METRIC_ID, MOVEMENTS, SALES, SALES_METRIC_ID
from tools import BackendError, create_tools
from tools._models import AS_OF_TOOLS
from .fixture_backend import FixtureBackend
from .graph import AnalyticsAgent
from .models import AgentResult
from .presentation import CASH_METHODS, TITLES, cash_source_matches, counterparty_labels, period_label


class Expected(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["completed", "needs_clarification", "failed"]
    tools: list[str] = Field(default_factory=list)
    totals: list[str | None] = Field(default_factory=list)
    arguments: list[dict] = Field(default_factory=list)
    rows: list[dict] = Field(default_factory=list)
    comparison_delta: str | None = None
    error_code: str | None = None
    warning_contains: str | None = None
    units: list[str] = Field(default_factory=list)
    source_rows: list[int] = Field(default_factory=list)
    source_kind: str | None = None
    no_calculations: bool = False
    message_patterns: list[str] = Field(default_factory=list)
    chart_type: Literal["bar", "line", "none"] | None = None
    verified: bool = False


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9_-]{1,80}$")
    question: str = Field(min_length=1, max_length=10000)
    category: str = "general"
    current_date: date = date(2026, 11, 11)
    selected_organization_id: str | None = None
    history: str = ""
    max_rows: int = Field(default=1000, ge=1)
    expect: Expected


def read_cases(path):
    cases = [EvalCase.model_validate_json(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
             if line.strip()]
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("Нужен непустой набор кейсов с уникальными id.")
    return cases


def read_onec_suite(folder=Path("evals/onec")):
    """Составить единый набор для живой базы из существующих эталонов в фиксированном порядке."""
    selection = {
        "smoke-v1.jsonl": ("cash-canonical", "cash-compare-years", "unsupported-revenue"),
        "sales-live.jsonl": None, "balances-live.jsonl": None,
        "payables-live.jsonl": None, "cash-live.jsonl": None,
    }
    cases, sources = [], {}
    seen = set()
    for filename, subset in selection.items():
        by_id = {case.id: case for case in read_cases(Path(folder) / filename)}
        ids = list(subset or by_id)
        if not by_id.keys() >= set(ids) or seen.intersection(ids):
            raise ValueError(f"В наборе 1С отсутствует или повторяется контрольный пример из {filename}.")
        cases.extend(by_id[key] for key in ids)
        sources[filename] = ids
        seen.update(ids)
    return cases, {"suite": "onec-live-v1", "sources": sources}


def contains(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(key in actual and contains(actual[key], value)
                                               for key, value in expected.items())
    return actual == expected


def source_matches_metric(record, source):
    """Проверить методику конкретной метрики независимо от наличия числового ответа."""
    arguments = record["arguments"]
    if record["tool"] in CASH_METHODS:
        return cash_source_matches(record, source)
    if record["tool"] in BALANCE_METRICS:
        metric_id = BALANCE_METRICS[record["tool"]]
        return (arguments.get("metric_id") == metric_id and source.get("entity") == BALANCE_REGISTERS[metric_id]
                and source.get("function") == "Balance" and source.get("timezone") == "Europe/Moscow"
                and source.get("as_of") == arguments["as_of"]
                and source.get("dimensions") == ["Организация", "Контрагент", "Договор"]
                and source.get("mandatory_filters") == {"positive_contract_balances": True}
                and source.get("counterparty_ids") == arguments.get("counterparty_ids", [])
                and source.get("group_by") == arguments.get("group_by", []))
    if record["tool"] in {"get_sales_turnovers", "get_top_counterparties"}:
        groups = ["counterparty_id"] if record["tool"] == "get_top_counterparties" else arguments.get("group_by", [])
        return (arguments.get("metric_id") == SALES_METRIC_ID and source.get("entity") == SALES
                and source.get("mandatory_filters") == {"active": True}
                and source.get("filters") == arguments.get("filters", {})
                and source.get("group_by") == groups and source.get("limit") == arguments.get("limit"))
    return (record["tool"] == "get_cash_receipts_by_direction"
            and arguments.get("metric_id") == METRIC_ID and source.get("entity") == MOVEMENTS
            and source.get("mandatory_filters") == {"active": True, "movement_kind": "Поступление"})


def counterparty_labels_match(records, charts):
    """Сверить каждую подпись графика с контрагентом из соответствующей строки."""
    entries = [(record, row) for record in records for row in record["data"].get("rows", [])]
    points = [point for chart in charts for point in chart.get("points", [])]
    if not entries or len(entries) != len(points):
        return False
    if any(not isinstance(row.get(field), str) or not row[field].strip()
           for _, row in entries for field in ("counterparty_id", "counterparty_name")):
        return False
    labels = counterparty_labels(row for _, row in entries)
    for (record, row), point in zip(entries, points):
        expected = labels[row["counterparty_id"]]
        actual = point.get("label")
        if len(records) > 1:
            args = record["arguments"]
            suffix = " / " + period_label(args)
            if args.get("filters", {}).get("direction_id"):
                if not isinstance(actual, str) or not actual.startswith(expected + " / ") or not actual.endswith(suffix):
                    return False
                continue
            expected += suffix
        if actual != expected:
            return False
    return True


def cash_labels_match(records, charts):
    """Сверить название направления из справочника 1С и период каждой непустой точки."""
    expected = []
    for record in records:
        if not record["data"]["rows"]:
            continue
        args = record["arguments"]
        label = period_label(args)
        if args.get("direction_id"):
            sources = record.get("sources", [])
            if len(sources) != 1 or not cash_source_matches(record, sources[0]):
                return False
            name = sources[0].get("direction_name")
            if not isinstance(name, str) or not name.strip():
                return False
            label = name + " / " + label
        expected.append(label)
    return expected == [point.get("label") for chart in charts for point in chart.get("points", [])]


def grade(result, expected, *, exact_arguments=False):
    checks = {"status": result.status == expected.status}
    ranking = any(row.get("tool") == "get_top_counterparties" for row in result.results)
    if expected.chart_type:
        if expected.chart_type == "none":
            checks["chart"] = not result.charts
        else:
            checks["chart"] = bool(result.charts) and all(c.get("type") == expected.chart_type for c in result.charts)
            known = [row["value"] for record in result.results for row in record["data"].get("rows", [])]
            actual = [point.get("value") for c in result.charts for point in c.get("points", [])]
            checks["chart_values"] = actual == known and bool(actual)
            checks["chart_sources"] = bool(result.charts) and all(
                c.get("source_steps") == list(dict.fromkeys(point.get("step_id") for point in c.get("points", [])))
                and set(c.get("source_steps", [])) <= {r["step_id"] for r in result.results}
                and c.get("source_steps") for c in result.charts) and [
                    (point.get("step_id"), point.get("value")) for c in result.charts for point in c.get("points", [])
                ] == [(record["step_id"], row["value"]) for record in result.results for row in record["data"].get("rows", [])]
            checks["chart_units"] = bool(result.charts) and all(
                c.get("unit") in {row["data"]["unit"] for row in result.results} for c in result.charts)
            if ranking or any(row.get("tool") in BALANCE_METRICS and
                              row["arguments"].get("group_by") == ["counterparty_id"] for row in result.results):
                checks["chart_labels"] = counterparty_labels_match(result.results, result.charts)
            if any(row.get("tool") in BALANCE_METRICS or row.get("tool") in CASH_METHODS for row in result.results):
                checks["chart_title"] = all(chart.get("title") == TITLES[result.results[0]["tool"]]
                                            for chart in result.charts)
            if any(row.get("tool") in CASH_METHODS for row in result.results):
                checks["chart_labels"] = cash_labels_match(result.results, result.charts)
    if expected.verified:
        verified = result.verification.get("checks", {})
        total_check = (verified.get("ranking_is_subset") is True and "table_totals" in verified
                       and verified["table_totals"] is None) if ranking else verified.get("table_totals") is True
        checks["verification"] = result.verification.get("status") == "passed" and total_check and all(
            verified.get(k) is True for k in ["complete", "decimal_format", "units", "source_parameters"])
    if expected.error_code:
        checks["error_code"] = (result.error or {}).get("code") == expected.error_code
    elif expected.status == "failed":
        checks["controlled_rejection"] = (result.error or {}).get("code") == "UNSUPPORTED_METRIC"
    if expected.tools:
        checks["tools"] = [row["tool"] for row in result.results] == expected.tools
    if expected.totals:
        checks["totals"] = [row["data"].get("total") for row in result.results] == expected.totals
    if exact_arguments and expected.arguments:
        checks["exact_arguments"] = [row["arguments"] for row in result.results] == [
            item["arguments"] for item in expected.arguments]
    unmatched = list(result.results)
    for i, expectation in enumerate(expected.arguments):
        match = next((j for j, record in enumerate(unmatched) if contains(record, expectation)), None)
        checks[f"arguments_{i}"] = match is not None
        if match is not None:
            unmatched.pop(match)
    if expected.rows:
        rows = [row for record in result.results for row in record["data"].get("rows", [])]
        checks["rows"] = len(rows) == len(expected.rows) and all(contains(actual, wanted) for actual, wanted in zip(rows, expected.rows))
    if expected.comparison_delta is not None:
        checks["comparison"] = bool(result.comparisons) and result.comparisons[0]["delta"] == expected.comparison_delta
    if expected.warning_contains:
        checks["warning"] = any(expected.warning_contains in warning for warning in result.warnings)
    if expected.units:
        checks["units"] = [row["data"].get("unit") for row in result.results] == expected.units
    if expected.source_rows:
        checks["source_rows"] = [row.get("stats", {}).get("rows") for row in result.results] == expected.source_rows
    if expected.source_kind:
        checks["provenance"] = bool(result.results) and all(
            row.get("complete") is True and any(source.get("kind") == expected.source_kind
                and contains(source, {key: row["arguments"][key] for key in ["organization_id", "direction_id", "period"] if key in row["arguments"]})
                and source.get("entity") and source.get("catalog_version") and source.get("semantic_version")
                and source_matches_metric(row, source)
                for source in row.get("sources", []) if isinstance(source, dict)) for row in result.results)
    if expected.no_calculations or expected.status == "needs_clarification":
        checks["no_calculations"] = not result.results and result.plan is None and not any(
            event.get("event") == "calculation" for event in result.trace) and bool(result.message.strip())
    for i, pattern in enumerate(expected.message_patterns):
        checks[f"message_{i}"] = re.search(pattern, result.message, flags=re.IGNORECASE) is not None
    if expected.status == "completed":
        checks["deadline"] = result.elapsed_seconds <= 60.5
    return {"passed": all(checks.values()), "checks": checks}


def write_json(path, payload):
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def default_output():
    stamp = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y%m%d-%H%M%S")
    return Path("runs") / f"{stamp}-{uuid4().hex[:6]}"


def git_info():
    try:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
        dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], text=True))
        return {"commit": head, "dirty": dirty}
    except (OSError, subprocess.CalledProcessError):
        return None


def code_hash():
    digest = hashlib.sha256()
    for directory in [Path(__file__).parent.parent / name for name in ["agent", "tools", "backend", "services"]]:
        for path in sorted(p for p in directory.rglob("*") if p.is_file() and p.suffix in {".py", ".md", ".json", ".toml"}):
            digest.update(str(path.relative_to(directory.parent)).encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


ONEC_LIMITS = {"cached": 10, "full": 60}


def onec_timing(result, context_seconds):
    """НФТ-1 относится к завершённому расчёту и учитывает получение контекста."""
    timing = {"context_seconds": context_seconds, "mode": None, "limit_seconds": None, "within_limit": None}
    if result.status != "completed" or not result.results:
        return timing
    if result.plan and len(result.plan["steps"]) != len(result.results):
        return timing
    cached = True
    for step in result.results:
        stats = step.get("stats") or {}
        if type(stats.get("rows")) is not int or stats["rows"] < 0:
            return timing
        if step["tool"] in AS_OF_TOOLS:
            hit = stats.get("cache_hit")
            if type(hit) not in (int, bool) or hit not in (0, 1):
                return timing
            cached = cached and bool(hit)
        else:
            # Движения и обороты всегда читаются без кэша срезов.
            cached = False
    mode = "cached" if cached else "full"
    timing.update(mode=mode, limit_seconds=ONEC_LIMITS[mode])
    if math.isfinite(result.elapsed_seconds) and result.elapsed_seconds > 0:
        timing["within_limit"] = result.elapsed_seconds <= ONEC_LIMITS[mode]
    return timing


def onec_summary(records):
    """Время, исходы и доступные счётчики расчётных шагов живого прогона."""
    completed = [row for row in records if row["result"]["status"] == "completed"]
    measured = [row for row in completed if row["onec"]["within_limit"] is not None]
    nfr1 = {"unmeasured": len(completed) - len(measured),
            "exceeded_cases": [row["run_key"] for row in measured if not row["onec"]["within_limit"]]}
    for mode, seconds in ONEC_LIMITS.items():
        group = [row for row in measured if row["onec"]["mode"] == mode]
        times = sorted(row["result"]["elapsed_seconds"] for row in group)
        count = sum(row["onec"]["within_limit"] for row in group)
        nfr1[mode] = {"limit_seconds": seconds, "measured": len(group), "within_limit": count,
                      "within_limit_rate": count / len(group) if group else None,
                      "p95_seconds": times[math.ceil(0.95 * len(times)) - 1] if times else None}

    failed = [row for row in records if row["result"]["status"] == "failed"]
    errors = sum(not row["grade"]["passed"] for row in failed)
    clarifications = sum(row["result"]["status"] == "needs_clarification" for row in records)
    # При ошибке граф сохраняет в трассировке уже выполненные шаги. Успешные шаги не дублируем.
    steps = [step.get("stats") or {} for row in completed for step in row["result"]["results"]]
    steps.extend((event.get("result") or {}).get("stats") or {} for row in failed
                 for event in row["result"].get("trace", []) if event.get("event") == "calculation")
    traffic = {}
    for field in ("upstream_requests", "upstream_bytes", "rows", "join_rows", "join_pages"):
        known = [s[field] for s in steps if type(s.get(field)) is int and s[field] >= 0]
        traffic[field] = {"observed": sum(known) if known else None, "measured_steps": len(known)}
    return {"nfr1": nfr1, "nfr7": {
        "clarifications": clarifications, "clarification_rate": clarifications / len(records),
        "errors": errors, "error_rate": errors / len(records), "expected_rejections": len(failed) - errors,
        "timeouts": sum((row["result"].get("error") or {}).get("code") == "TIMEOUT" for row in failed),
        "calculation_steps": len(steps), "traffic": traffic,
    }}


def summarize(records):
    elapsed = sorted(row["result"]["elapsed_seconds"] for row in records)
    known_costs = [row["result"]["cost_usd"] for row in records if row["result"]["cost_usd"] is not None]
    from decimal import Decimal
    return {"cases": len(records), "passed": sum(row["grade"]["passed"] for row in records),
        "pass_rate": sum(row["grade"]["passed"] for row in records) / len(records) if records else 0,
        "mean_seconds": statistics.mean(elapsed) if elapsed else 0,
        "p95_seconds": elapsed[max(0, (95 * len(elapsed) + 99) // 100 - 1)] if elapsed else 0,
        "input_tokens": sum(row["result"]["usage"].get("input_tokens", 0) for row in records),
        "output_tokens": sum(row["result"]["usage"].get("output_tokens", 0) for row in records),
        "cost_usd": str(sum((Decimal(value) for value in known_costs), Decimal(0))) if known_costs else None,
        "cost_coverage": len(known_costs) / len(records) if records else 0,
        "failed_cases": [row["run_key"] for row in records if not row["grade"]["passed"]],
        **({"onec": onec_summary(records)} if records and all("onec" in row for row in records) else {})}


async def evaluate(model, cases, *, settings, output, provider_config, prompt=None, timeout=60, repeat=1, progress=None,
                   backend="fixture", onec_url="http://127.0.0.1:8011", onec_token="", allow_demo_metrics=False,
                   reference=None, snapshot=None):
    if backend not in {"fixture", "onec", "onec-snapshot", "onec-replay"}:
        raise ValueError("Unknown evaluation backend")
    v3 = (reference or {}).get("version") in {"onec-golden-v3", "onec-acceptance-v3"}
    if v3:
        if backend not in {"onec", "onec-replay"} or not allow_demo_metrics:
            raise ValueError("Для golden-v3 нужен --backend onec-replay или onec с --allow-demo.")

    def make_backend(case=None):
        if backend == "fixture":
            return FixtureBackend(max_rows=case.max_rows if case else 1000)
        if backend == "onec-replay":
            if snapshot is None:
                raise ValueError("Для onec-replay нужен --snapshot с папкой сохранённых страниц 1С.")
            from .onec_replay import ReplayBackend
            return ReplayBackend(snapshot)
        if backend == "onec-snapshot":
            if snapshot is None:
                raise ValueError("Для onec-snapshot нужен --snapshot с папкой захваченных данных.")
            from .onec_snapshot import OneCSnapshotBackend
            return OneCSnapshotBackend(snapshot)
        from backend.integrations.onec_data_backend import OneCDataBackend
        return OneCDataBackend(onec_url, onec_token)

    async def context_for(source, request_id):
        if backend == "fixture":
            return source.context(request_id, timeout_seconds=timeout)
        return await source.context(request_id, timeout_seconds=timeout, allow_demo_metrics=allow_demo_metrics)

    async def close(source):
        if backend != "fixture":
            await source.close()

    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise ValueError("Папка результатов уже содержит файлы; выберите новую --out.")
    output.mkdir(parents=True, exist_ok=True)
    first_backend = make_backend()
    agent = AnalyticsAgent(model, first_backend, settings=settings, prompt=prompt)
    try:
        toolset = create_tools(first_backend, await context_for(first_backend, "snapshot"))
        dataset_hash = (first_backend.fingerprint if backend != "onec" else
            hashlib.sha256(json.dumps(first_backend.bootstrap_info, sort_keys=True).encode()).hexdigest())
        if backend == "onec-snapshot" and reference and reference.get("snapshot_sha256") != dataset_hash:
            raise ValueError("Снимок не совпадает с источником golden set; выберите соответствующий набор.")
    finally:
        await close(first_backend)
    (output / "prompt.md").write_text(agent.prompt, encoding="utf-8")
    if settings.planner_mode == "structured":
        from .planning import Intent
        write_json(output / "intent.schema.json", Intent.model_json_schema())
    write_json(output / "tools.json", [convert_to_openai_tool(tool) for tool in toolset])
    (output / "cases.jsonl").write_text("".join(case.model_dump_json() + "\n" for case in cases), encoding="utf-8")
    write_json(output / "manifest.json", {"created_at": datetime.now(ZoneInfo("Europe/Moscow")).isoformat(),
        "provider": provider_config, "agent": settings.model_dump(), "timeout_seconds": timeout, "repeat": repeat,
        "backend": {"fixture": "synthetic", "onec": "onec_live", "onec-snapshot": "onec_snapshot",
                    "onec-replay": "onec_replay"}[backend], "dataset_hash": dataset_hash,
        "dataset_hash_kind": "catalog_only_not_rows" if backend == "onec" else "pages" if backend == "onec-replay" else "records",
        "allow_demo_metrics": allow_demo_metrics, "reference": reference,
        "cases_hash": hashlib.sha256((output / "cases.jsonl").read_bytes()).hexdigest(),
        "code_hash": code_hash(), "git": git_info(),
        "packages": {name: version(name) for name in ["langgraph", "langchain-core", "langchain-openrouter", "pydantic"]}})
    records = []
    with (output / "results.jsonl").open("w", encoding="utf-8") as stream:
        for repetition in range(1, repeat + 1):
            for case in cases:
                source = make_backend(case)
                agent = AnalyticsAgent(model, source, settings=settings, prompt=prompt)
                started = time.monotonic()
                context_seconds = None
                request_id = uuid4().hex
                try:
                    async with asyncio.timeout(timeout):
                        context = await context_for(source, request_id)
                        context_seconds = time.monotonic() - started
                        remaining = timeout - context_seconds
                        if remaining <= 0:
                            raise TimeoutError
                        result = await agent.arun(case.question, replace(context, timeout_seconds=remaining),
                            current_date=case.current_date, selected_organization_id=case.selected_organization_id, history=case.history)
                    result.elapsed_seconds = time.monotonic() - started
                except (BackendError, TimeoutError) as exc:
                    code = exc.code if isinstance(exc, BackendError) else "TIMEOUT"
                    message = exc.message if isinstance(exc, BackendError) else "Истекло время запроса, включая bootstrap."
                    result = AgentResult(status="failed", request_id=request_id, message=message,
                        error={"code": code, "message": message}, elapsed_seconds=time.monotonic() - started)
                finally:
                    await close(source)
                record = {"run_key": f"{case.id}#{repetition}", "case_id": case.id, "question": case.question,
                          "input": case.model_dump(mode="json", exclude={"expect"}),
                          "expected": case.expect.model_dump(mode="json"), "result": result.model_dump(mode="json"),
                          "category": case.category, "grade": grade(result, case.expect, exact_arguments=v3),
                          "backend_calls": source.calls}
                if backend == "onec":
                    record["onec"] = onec_timing(result, context_seconds)
                records.append(record)
                stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
                stream.flush()
                write_json(output / "summary.json", {**summarize(records), "planned_cases": len(cases) * repeat,
                                                     "complete": len(records) == len(cases) * repeat})
                if progress:
                    progress(record)
    by_category = {}
    for record in records:
        group = by_category.setdefault(record["category"], {"cases": 0, "passed": 0})
        group["cases"] += 1
        group["passed"] += int(record["grade"]["passed"])
    summary = {**summarize(records), "planned_cases": len(cases) * repeat, "complete": True, "by_category": by_category}
    write_json(output / "summary.json", summary)
    return summary


def compare_runs(before, after):
    def load(folder):
        return {row["run_key"]: row for row in [json.loads(line) for line in (Path(folder) / "results.jsonl").read_text().splitlines() if line]}
    old, new = load(before), load(after)
    common = sorted(old.keys() & new.keys())
    if not common:
        raise ValueError("В прогонах нет общих кейсов.")
    for key in common:
        if (old[key]["input"], old[key]["expected"]) != (new[key]["input"], new[key]["expected"]):
            raise ValueError("Изменились входы или эталоны; сравнивайте один и тот же набор кейсов.")
    old_manifest = json.loads((Path(before) / "manifest.json").read_text())
    new_manifest = json.loads((Path(after) / "manifest.json").read_text())
    if old_manifest["dataset_hash"] != new_manifest["dataset_hash"]:
        raise ValueError("В прогонах различаются тестовые данные.")
    return {"common_cases": len(common),
            "warnings": ["Данные живой 1С могут изменяться; хеш каталога не подтверждает неизменность записей."]
                if any(m.get("backend") == "onec_live" for m in [old_manifest, new_manifest]) else [],
            "before": summarize([old[key] for key in common]),
            "after": summarize([new[key] for key in common]),
            "improved": [key for key in common if not old[key]["grade"]["passed"] and new[key]["grade"]["passed"]],
            "regressed": [key for key in common if old[key]["grade"]["passed"] and not new[key]["grade"]["passed"]],
            "only_before": sorted(old.keys() - new.keys()), "only_after": sorted(new.keys() - old.keys())}
