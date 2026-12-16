"""Нагрузочная проверка агента и сервиса 1С на локальных данных без сетевых обращений."""

import argparse
import asyncio
from collections import Counter
from datetime import date
from decimal import Decimal
import json
from math import ceil
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx

from agent import AgentSettings, AnalyticsAgent
from backend.integrations.onec_data_backend import OneCDataBackend
from scripts.check_onec import CheckIntentPlanner, OPERATIONS, control_question
from scripts.onec_load_source import DIRECTION_NAME, LocalOData, ORG, PARTIES, TOP, party
from services.onec_data.client import ODataReader
from services.onec_data.config import DataSettings
from services.onec_data.main import create_app
from services.onec_data.models import CATALOGS, SALES_METRIC_ID
from services.onec_data.semantics import DEFAULT_CATALOG
from services.onec_data.service import OneCDataService
from tools import BackendError


PERIOD = {"start": "2025-01-01", "end_exclusive": "2025-02-01"}
BALANCE_CASES = {"cash-balance", "balances", "payables"}


def expected(rows):
    """Независимые суммы по числу чётных и нечётных строк и циклу продаж."""
    positive, negative = (rows + 1) // 2, rows // 2
    receipts = Decimal("5.25") * positive
    outflows = Decimal("2.00") * negative
    cycles, tail = divmod(rows, PARTIES)
    sales = (cycles * PARTIES * (PARTIES + 1) + tail * (tail + 1)) // 2
    totals = {"receipts": receipts, "outflows": outflows, "net-flow": receipts - outflows,
              "sales": sales, "top": sales, "cash-balance": 6 * positive - negative,
              "balances": 5 * positive, "payables": 8 * positive}
    amounts = [(party(i), (i + 1) * (cycles + int(i < tail))) for i in range(min(rows, PARTIES))]
    leaders = sorted(amounts, key=lambda pair: (-pair[1], pair[0]))[:TOP]
    return {key: f"{value:.2f}" for key, value in totals.items()}, leaders


def control(metric):
    operation = OPERATIONS[metric]
    metric_id = SALES_METRIC_ID if metric == "top" else operation.removeprefix("get_")
    args = argparse.Namespace(metric=metric, as_of="2025-02-01", compare_as_of=None, by_counterparty=False, chart=None)
    return control_question(args, [PERIOD], DIRECTION_NAME if metric == "receipts" else None,
                            metric_id, operation, TOP if metric == "top" else None)


async def measure(app, metric, total, leaders):
    """Измерить один запрос с загрузкой контекста и проверкой результата в режиме structured."""
    question, intent = control(metric)
    started = perf_counter()
    backend = OneCDataBackend("http://local.invalid", transport=httpx.ASGITransport(app=app))
    error = None
    stats = {}
    try:
        async with asyncio.timeout(60):
            context = await backend.context(uuid4().hex, allow_demo_metrics=True)
            agent = AnalyticsAgent(CheckIntentPlanner(intent=intent), backend, settings=AgentSettings())
            result = await agent.arun(question, context, current_date=date(2025, 2, 1), selected_organization_id=ORG)
            if result.status != "completed":
                error = (result.error or {}).get("code", result.status)
            elif result.verification.get("status") != "passed" or len(result.results) != 1:
                error = "INVALID_RESULT"
            else:
                record = result.results[0]
                stats = record["stats"]
                if record["tool"] != OPERATIONS[metric] or record["data"]["total"] != total:
                    error = "WRONG_TOTAL"
                if metric == "top":
                    actual = [(row["counterparty_id"], Decimal(row["value"])) for row in record["data"]["rows"]]
                    if actual != leaders or stats.get("join_rows") != len(leaders):
                        error = "WRONG_RANKING"
    except BackendError as exc:
        error = exc.code
    except TimeoutError:
        error = "TIMEOUT"
    finally:
        await backend.close()
    return perf_counter() - started, error, stats


async def wave(app, source, metric, phase, settings, total, leaders):
    before = source.requests.copy()
    initial_bytes = source.body_bytes
    samples = await asyncio.gather(*(measure(app, metric, total, leaders) for _ in range(settings.parallel)))
    requests = source.requests - before
    times = sorted(elapsed for elapsed, _, _ in samples)
    failed = Counter(error for _, error, _ in samples if error)
    hits = sum(stats.get("cache_hit", 0) for _, _, stats in samples)
    limit = 10 if phase == "warm" else 60
    # При параллельном старте запрос, дождавшийся загрузки того же среза, уже получит cache_hit=1.
    violations = sum(elapsed > (10 if stats.get("cache_hit") else limit) for elapsed, _, stats in samples)
    checks = {}
    if phase == "warm":
        checks["all_cached"] = hits == len(samples) and not requests
    elif phase == "cold":
        register_reads = sum(count for key, count in requests.items() if key.startswith("AccumulationRegister_"))
        checks["one_read"] = hits == len(samples) - 1 and register_reads == settings.rows // settings.page_size + 1
    elif metric == "top":
        checks["batched_join"] = requests[CATALOGS["counterparty"]] == len(samples) * ceil(TOP / 16)
    return {
        "metric": metric, "phase": phase, "samples": len(samples),
        "passed": not failed and not violations and all(checks.values()),
        "errors": dict(failed), "checks": checks, "limit_seconds": limit, "over_limit": violations,
        "p95_seconds": round(times[ceil(0.95 * len(times)) - 1], 4), "max_seconds": round(times[-1], 4),
        "cache_hits": hits, "odata_requests": sum(requests.values()), "odata_bytes": source.body_bytes - initial_bytes,
        "join_requests": requests[CATALOGS["counterparty"]],
    }


async def run(options):
    source = LocalOData(options.rows, options.latency_ms)
    settings = DataSettings(
        _env_file=None, odata_base_url="https://load.invalid/odata", odata_username="local", odata_password="local",
        onec_base_id="load", onec_data_token="", onec_organization_ids="", onec_semantic_catalog=DEFAULT_CATALOG,
        onec_metadata_state_dir=None, onec_metadata_refresh_seconds=0, onec_metadata_ttl_seconds=3600,
        onec_balance_ttl_seconds=3600, onec_catalog_ttl_seconds=3600, odata_page_size=options.page_size,
        odata_max_rows=5000, odata_requests_per_second=options.rps, odata_max_retries=0, odata_max_connections=4,
        odata_timeout_seconds=60, odata_pool_timeout_seconds=60,
    )
    reader = ODataReader(settings, transport=httpx.MockTransport(source))
    totals, leaders = expected(options.rows)
    results = []
    try:
        service = OneCDataService(reader)
        app = create_app(service)
        app.state.service = service
        for iteration in range(options.rounds):
            service.balances.clear_cache()
            service.cash_balance.clear_cache()
            for metric in ([options.metric] if options.metric else OPERATIONS):
                phases = ("cold", "warm") if metric in BALANCE_CASES else ("full",)
                for phase in phases:
                    group = await wave(app, source, metric, phase, options, totals[metric], leaders)
                    results.append({"round": iteration + 1, **group})
    finally:
        await reader.close()
    return {
        "mode": "local_mock_odata", "planner": "control_structured", "catalog": service.catalog.digest,
        "parameters": {key: getattr(options, key)
                       for key in ("metric", "rows", "parallel", "page_size", "rps", "latency_ms", "rounds")},
        "passed": all(item["passed"] for item in results), "samples": sum(item["samples"] for item in results),
        "odata_requests": sum(source.requests.values()), "odata_bytes": source.body_bytes, "groups": results,
    }


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metric", choices=OPERATIONS, help="Один сценарий вместо полного набора")
    parser.add_argument("--rows", type=int, default=1000, help="Строк на регистр, 20–4980")
    parser.add_argument("--parallel", type=int, default=3, help="Одновременных вопросов, 1–8")
    parser.add_argument("--rounds", type=int, default=1, help="Число серий, 1–10")
    parser.add_argument("--page-size", type=int, default=100, help="Размер страницы, 20–1000")
    parser.add_argument("--rps", type=float, default=50, help="Лимит GET в секунду для локальной подмены, 1–50")
    parser.add_argument("--latency-ms", type=float, default=5, help="Искусственная задержка ответа 0–500 мс")
    parser.add_argument("--out", type=Path, help="Новый файл JSON для отчёта")
    args = parser.parse_args(argv)
    for key, low, high in (("rows", TOP, 5000 - TOP), ("parallel", 1, 8), ("rounds", 1, 10),
                           ("page_size", 20, 1000), ("rps", 1, 50), ("latency_ms", 0, 500)):
        if not low <= getattr(args, key) <= high:
            parser.error(f"Допустимые значения --{key.replace('_', '-')} от {low} до {high}")
    if args.out and args.out.exists():
        parser.error("Укажите новый файл отчёта.")
    return args


def main():
    args = options()
    report = asyncio.run(run(args))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("x", encoding="utf-8") as file:
            json.dump(report, file, ensure_ascii=False, indent=2)
            file.write("\n")
    print("Локальная подмена OData и контрольный планировщик. Обращений к внешним системам нет.")
    print("Сценарий            Режим   Запросы  Кэш  GET   p95, с   Макс, с   Итог")
    for group in report["groups"]:
        status = "OK" if group["passed"] else f"Ошибка {group['errors']} {group['checks']}"
        print(f"{group['metric']:19} {group['phase']:7} {group['samples']:7} {group['cache_hits']:4}"
              f" {group['odata_requests']:4} {group['p95_seconds']:8.3f} {group['max_seconds']:9.3f}   {status}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
