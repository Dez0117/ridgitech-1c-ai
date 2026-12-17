"""Сквозная проверка HTTP, инструментов и графа на реальной 1С без внешней LLM."""

import argparse
import asyncio
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import json
import os
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo
from unittest.mock import patch
from dotenv import load_dotenv

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from agent.graph import AnalyticsAgent
from agent.models import AgentSettings
from agent.planning import normalized
from agent.presentation import TITLES, cash_source_matches, counterparty_labels, period_label, verify_cash
from backend.integrations.onec_data_backend import OneCDataBackend
from backend.integrations.agent_service import AgentService
from backend.config import settings
from services.onec_data.models import (
    BALANCE_METRICS, BALANCE_REGISTERS, CASH_BALANCE, CASH_BALANCE_METRIC_ID,
    METRIC_ID, MOVEMENTS, NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID, SALES_METRIC_ID,
)
from tools import BackendError


OPERATIONS = {
    "receipts": "get_cash_receipts_by_direction",
    "outflows": "get_cash_outflows",
    "net-flow": "get_net_cash_flow",
    "cash-balance": "get_cash_balance",
    "sales": "get_sales_turnovers",
    "top": "get_top_counterparties",
    "balances": "get_customer_balances",
    "payables": "get_supplier_balances",
}
CASH_METRICS = {
    "get_cash_outflows": OUTFLOWS_METRIC_ID,
    "get_net_cash_flow": NET_FLOW_METRIC_ID,
    "get_cash_balance": CASH_BALANCE_METRIC_ID,
}
CASH_FILTERS = {
    "get_cash_outflows": {"active": True, "movement_kind": "Выбытие"},
    "get_net_cash_flow": {"active": True},
    "get_cash_balance": {},
}


class CheckPlanner(BaseChatModel):
    """Возвращает заранее подготовленный план для проверки выполнения графа."""

    plan: dict

    @property
    def _llm_type(self):
        return "local-check"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        message = AIMessage(content="", tool_calls=[{"id": "check-plan", "name": "submit_query_plan", "args": {"plan": self.plan}, "type": "tool_call"}])
        return ChatResult(generations=[ChatGeneration(message=message)])


class CheckIntentPlanner(BaseChatModel):
    """Возвращает контрольное намерение для режима structured без внешней модели."""

    intent: dict

    @property
    def _llm_type(self):
        return "local-structured-check"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps(self.intent)))])


def checked_periods(args):
    """Проверить настройки до первого обращения к сервису."""
    if args.as_of is not None:
        raise ValueError("Параметр --as-of доступен для balances, payables и cash-balance.")
    if args.counterparty is not None or args.by_counterparty:
        raise ValueError("Параметры --counterparty и --by-counterparty доступны для balances и payables.")
    if args.direction is not None and not args.direction.strip():
        raise ValueError("Укажите непустое название направления или UUID.")
    if args.limit is not None and (args.metric != "top" or not 1 <= args.limit <= 100):
        raise ValueError("Параметр --limit доступен только для --metric top и принимает значения от 1 до 100.")
    if args.metric == "top":
        if args.compare_start or args.compare_end_exclusive:
            raise ValueError("Проверка топа выполняется за один период.")
        if args.chart and (args.chart != "bar" or (args.limit or 5) > 24):
            raise ValueError("Для топа доступна столбчатая диаграмма с лимитом до 24 контрагентов.")
    if (args.compare_start is None) != (args.compare_end_exclusive is None):
        raise ValueError("Для сравнения задайте оба параметра: --compare-start и --compare-end-exclusive.")
    pairs = [(args.start if args.start is not None else "2025-01-01",
              args.end_exclusive if args.end_exclusive is not None else "2025-02-01")]
    if args.compare_start is not None:
        pairs.append((args.compare_start, args.compare_end_exclusive))
    periods = []
    for left, right in pairs:
        start, end = date.fromisoformat(left), date.fromisoformat(right)
        if (args.planner_mode == "structured" or OPERATIONS[args.metric] in CASH_METRICS) and not all(
                2000 <= day.year <= 2099 for day in (start, end)):
            raise ValueError("Обе даты каждого периода должны быть в диапазоне 2000–2099 годов.")
        if not start < end or (end - start).days > 366:
            raise ValueError("Начало периода должно быть раньше окончания, длина — не более 366 дней.")
        periods.append({"start": start.isoformat(), "end_exclusive": end.isoformat()})
    if len(periods) == 2 and periods[0] == periods[1]:
        raise ValueError("Для сравнения укажите разные периоды.")
    check_chart_options(args, len(periods))
    return periods


def check_chart_options(args, count):
    if args.chart and args.planner_mode != "structured":
        raise ValueError("Проверка графика доступна в режиме --planner-mode structured.")
    if args.chart == "line" and count < 2:
        raise ValueError("Для линейного графика задайте второй период или дату сравнения.")


def balance_point(value, option):
    """Срез задаётся календарной датой без границ периода или времени суток."""
    try:
        day = date.fromisoformat(value or "")
        if day.isoformat() != value or not 2000 <= day.year <= 2099:
            raise ValueError
    except ValueError:
        raise ValueError(f"Укажите {option} ГГГГ-ММ-ДД в диапазоне 2000–2099 годов.") from None
    return datetime.combine(day, time.min, tzinfo=ZoneInfo("Europe/Moscow")).isoformat()


def checked_balance_dates(args):
    if any(value is not None for value in (args.start, args.end_exclusive, args.compare_start,
                                           args.compare_end_exclusive, args.direction, args.limit)):
        raise ValueError("Для среза задайте --as-of без интервала, направления или лимита.")
    first = balance_point(args.as_of, "--as-of")
    if args.metric == "cash-balance":
        if args.counterparty is not None or args.by_counterparty:
            raise ValueError("Для денежного остатка недоступны отбор и разбивка по контрагентам.")
        points = [first]
        if args.compare_as_of is not None:
            second = balance_point(args.compare_as_of, "--compare-as-of")
            if second == first:
                raise ValueError("Для сравнения укажите разные даты денежных остатков.")
            points.append(second)
        check_chart_options(args, len(points))
        return points
    if args.chart and (args.chart != "bar" or not args.by_counterparty or args.planner_mode != "structured"):
        raise ValueError("Для задолженности график доступен с --by-counterparty --chart bar в режиме structured.")
    if args.counterparty is not None and not 1 <= len(args.counterparty.strip()) <= 200:
        raise ValueError("Укажите полное название контрагента длиной до 200 символов или UUID.")
    return [first]


async def resolve_counterparty(backend, context, query):
    """Не передавать в расчёт частичные или неоднозначные совпадения."""
    query = query.strip()
    try:
        key = str(UUID(query))
    except ValueError:
        key = None
    lookup = await backend.call("resolve_dimension", {"dimension": "counterparty", "query": key or query},
                                context=context, timeout=60)
    if lookup.complete is not True:
        raise BackendError("INCOMPLETE_DATA", "Поиск контрагента неполный. Укажите UUID.")
    if not isinstance(lookup.data, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("name"), str)
            for row in lookup.data):
        raise ValueError("Некорректный ответ справочника контрагентов.")
    if key:
        matches = [row for row in lookup.data if row["id"] == key]
    else:
        name = query.casefold().replace("ё", "е")
        matches = [row for row in lookup.data if row["name"].strip().casefold().replace("ё", "е") == name]
    if len(matches) != 1:
        raise ValueError("Контрагент отсутствует или неоднозначен. Укажите точное имя или UUID.")
    return matches[0]


def verify_ranking(top, grouped, limit):
    """Сверить состав и порядок топа с полным оборотом в разрезе контрагентов."""
    if top.complete is not True or grouped.complete is not True:
        raise BackendError("INCOMPLETE_DATA", "Не удалось получить все группы для сверки топа.")
    try:
        rows = grouped.data["rows"]
        if not isinstance(rows, list) or len({row["counterparty_id"] for row in rows}) != len(rows):
            raise ValueError("Некорректная группировка продаж по контрагентам.")
        with localcontext() as decimal_context:
            decimal_context.prec = 50
            ranked = sorted(rows, key=lambda row: (-Decimal(row["value"]), row["counterparty_id"]))
            total = sum(Decimal(row["value"]) for row in rows) if rows else None
        expected = [(i, row["counterparty_id"], row["counterparty_name"], row["value"])
                    for i, row in enumerate(ranked[:limit], 1)]
        actual = [(row["rank"], row["counterparty_id"], row["counterparty_name"], row["value"])
                  for row in top.data["rows"]]
        if (any(type(rank) is not int for rank, *_ in actual) or actual != expected or
                top.data["unit"] != grouped.data["unit"] or
                top.data["total"] != grouped.data["total"] or
                (Decimal(grouped.data["total"]) if grouped.data["total"] is not None else None) != total):
            raise ValueError("Топ или полный оборот расходятся с группировкой продаж по контрагентам.")
    except (TypeError, KeyError, InvalidOperation):
        raise ValueError("Некорректные данные для сверки топа контрагентов.") from None


def verify_balance_source(sources, arguments, operation, versions):
    metric_id = BALANCE_METRICS[operation]
    expected = {"kind": "odata", "entity": BALANCE_REGISTERS[metric_id], "function": "Balance",
                "semantic_version": versions["semantic_version"], "catalog_version": versions["catalog_version"],
                "timezone": "Europe/Moscow", "dimensions": ["Организация", "Контрагент", "Договор"],
                "mandatory_filters": {"positive_contract_balances": True},
                **{key: arguments[key] for key in ("organization_id", "as_of", "counterparty_ids", "group_by")}}
    if (arguments.get("metric_id") != metric_id or
            not isinstance(sources, list) or len(sources) != 1 or not isinstance(sources[0], dict) or
            any(sources[0].get(key) != value for key, value in expected.items())):
        raise ValueError("Источник задолженности не соответствует срезу, организации, отбору или группировке.")


async def check_balance_groups(backend, context, arguments, direct, operation, definition):
    """Сопоставить итог с отдельной разбивкой по контрагентам того же регистра."""
    verify_balance_source(direct.sources, arguments, operation, definition)
    alternate = {**arguments, "group_by": [] if arguments["group_by"] else ["counterparty_id"]}
    other = await backend.call(operation, alternate, context=context, timeout=60)
    if not other.complete:
        raise BackendError("INCOMPLETE_DATA", "Получены неполные данные для сверки задолженности.")
    verify_balance_source(other.sources, alternate, operation, definition)
    summary, grouped = (other, direct) if arguments["group_by"] else (direct, other)
    try:
        total, groups = summary.data["total"], grouped.data["rows"]
        count = summary.stats["rows"]
        if (type(count) is not int or count < len(groups) or count != grouped.stats["rows"] or
                summary.data["unit"] != grouped.data["unit"] or grouped.data["total"] != total or
                (count == 0) != (total is None) or
                [row["value"] for row in summary.data["rows"]] != ([] if total is None else [total])):
            raise ValueError("Итог задолженности расходится с разбивкой по контрагентам.")
        seen = set()
        with localcontext() as decimal_context:
            decimal_context.prec = 50
            calculated = Decimal(0)
            for row in groups:
                key, value = row["counterparty_id"], Decimal(row["value"])
                if (str(UUID(key)) != key or key in seen or not row["counterparty_name"].strip() or
                        (arguments["counterparty_ids"] and key not in arguments["counterparty_ids"]) or
                        not value.is_finite() or value <= 0):
                    raise ValueError("Некорректная группа задолженности по контрагенту.")
                seen.add(key)
                calculated += value
            if total is not None and calculated != Decimal(total):
                raise ValueError("Сумма задолженности по контрагентам расходится с общим итогом.")
        return {"status": "passed", "groups_checked": len(groups)}
    except (AttributeError, TypeError, KeyError, InvalidOperation):
        raise ValueError("Некорректные данные для сверки задолженности.") from None


def verify_cash_source(sources, arguments, operation, versions):
    """Сверить источник каждого шага и итогового ответа с контрольным запросом."""
    record = {"tool": operation, "arguments": arguments}
    if (not isinstance(sources, list) or len(sources) != 1 or not cash_source_matches(record, sources[0])
            or any(sources[0].get(key) != versions[key] for key in ("semantic_version", "catalog_version"))):
        raise ValueError("Источник денежных средств не соответствует метрике, организации, датам или отбору.")


def verify_cash_read(read, arguments, operation, definition):
    """Сверить итог с таблицей, а чистый поток с обеими составляющими до запуска графа."""
    try:
        total = read.data["total"]
        if (read.data["unit"] != definition["unit"] or not isinstance(read.data["rows"], list)
                or (total is None) != (read.stats["rows"] == 0)
                or (total is not None and (not isinstance(total, str) or not Decimal(total).is_finite()))):
            raise ValueError("Неверная таблица денежных сумм или единица измерения.")
        verify_cash(definition, {"tool": operation, "arguments": arguments, "sources": read.sources,
                                 "data": read.data, "stats": read.stats})
    except (AttributeError, TypeError, KeyError, InvalidOperation):
        raise ValueError("Некорректные данные для сверки денежной метрики.") from None


def verify_path(result, expected, parameters, *, operation, mode, chart, direction_name):
    """Сверить результат графа или AgentService с прямыми чтениями тех же периодов или среза."""
    if result.status != "completed":
        if result.error:
            problem = result.error
            raise BackendError(problem["code"], problem["message"], problem.get("retryable") is True,
                               details=problem.get("details"))
        raise ValueError("Сквозная проверка не завершила расчёт: " + result.message)
    if (len(result.results) != len(expected) or
            any(record["tool"] != operation or record.get("complete") is not True or
                record["arguments"] != arguments or record["data"] != direct.data
                for record, direct, arguments in zip(result.results, expected, parameters))):
        raise ValueError("Сквозная проверка вернула другие параметры, неполные данные или отличающийся итог.")
    if mode == "structured" and result.verification.get("status") != "passed":
        raise ValueError("Результат не прошёл проверку режима structured.")
    comparisons = []
    if len(expected) == 2 and all(direct.data["total"] is not None for direct in expected):
        with localcontext() as decimal_context:
            decimal_context.prec = 50
            first, second = (Decimal(direct.data["total"]) for direct in expected)
            delta = (first - second).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            percent = (delta / second * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if second else None
        comparisons = [{"first_step": result.results[0]["step_id"], "second_step": result.results[1]["step_id"],
                        "delta": str(delta), "percent": str(percent) if percent is not None else None,
                        "unit": expected[0].data["unit"]}]
    if result.comparisons != comparisons:
        raise ValueError("Сравнение периодов не соответствует прямым итогам.")
    if operation in BALANCE_METRICS or operation in CASH_METRICS:
        plan = result.plan or {}
        steps = plan.get("steps", [])
        versions = expected[0].sources[0]
        if (plan.get("metric_id") != parameters[0]["metric_id"]
                or plan.get("organization_id") != parameters[0]["organization_id"]
                or any(plan.get(field) != versions[field] for field in ("semantic_version", "catalog_version"))
                or not isinstance(steps, list) or len(steps) != len(parameters)
                or len(result.sources) != len(parameters)):
            raise ValueError("План расчёта или число источников не соответствуют запросу.")
        verify_source = verify_balance_source if operation in BALANCE_METRICS else verify_cash_source
        for step, record, arguments, source in zip(steps, result.results, parameters, result.sources):
            if (not isinstance(step, dict) or step.get("tool") != operation
                    or step.get("arguments") != arguments or step.get("step_id") != record["step_id"]):
                raise ValueError("Шаг плана не совпадает с выбранной операцией и отбором.")
            verify_source(record.get("sources"), arguments, operation, versions)
            verify_source([source], arguments, operation, versions)
    if operation == "get_top_counterparties" or (operation in BALANCE_METRICS and parameters[0]["group_by"]):
        rows = expected[0].data["rows"]
        labels = counterparty_labels(rows)
        points = [{"label": labels[row["counterparty_id"]], "value": row["value"], "step_id": result.results[0]["step_id"]}
                  for row in rows]
    else:
        prefix = f"{direction_name} / " if direction_name else ""
        points = [{"label": prefix + period_label(arguments),
                   "value": direct.data["total"], "step_id": record["step_id"]}
                  for direct, record, arguments in zip(expected, result.results, parameters) if direct.data["rows"]]
    if chart and points and (chart != "line" or len(points) >= 2):
        if (len(result.charts) != 1 or result.charts[0].get("type") != chart or
                ((operation in BALANCE_METRICS or operation in CASH_METRICS)
                 and result.charts[0].get("title") != TITLES[operation]) or
                result.charts[0].get("unit") != expected[0].data["unit"] or
                result.charts[0].get("points") != points or
                result.charts[0].get("source_steps") != list(dict.fromkeys(point["step_id"] for point in points))):
            raise ValueError("График не соответствует направлению, периодам, итогам или шагам расчёта.")
    elif result.charts:
        raise ValueError("График построен без запроса или по пустой выборке.")


def control_question(args, periods, direction_text, metric_id, operation, limit, counterparty=None):
    """Построить вопрос и намерение с теми же датами и отбором, что у прямого чтения."""
    if operation == "get_cash_balance":
        days = [args.as_of]
        if args.compare_as_of:
            days.append(args.compare_as_of)
            question = f"Сравни остаток денежных средств на {args.as_of} и {args.compare_as_of}"
        else:
            question = f"Покажи остаток денежных средств на начало дня {args.as_of}"
        requests = [{"organization_text": None, "direction_text": None, "counterparty_text": None,
                     "period_text": None, "as_of_text": day} for day in days]
    elif operation in BALANCE_METRICS:
        subject = ("кредиторскую задолженность перед поставщиками" if args.metric == "payables"
                   else "дебиторскую задолженность покупателей")
        question = f"Покажи {subject} на начало дня {args.as_of}"
        if counterparty:
            question += f" по контрагенту {counterparty['id']}"
        if args.by_counterparty:
            question += " с разбивкой по контрагентам"
        requests = [{"organization_text": None, "direction_text": None,
                     "counterparty_text": counterparty["id"] if counterparty else None,
                     "period_text": None, "as_of_text": args.as_of}]
    else:
        spans = [f"с {period['start']} до {period['end_exclusive']}" for period in periods]
        if args.metric == "top":
            question = f"Покажи топ-{limit} контрагентов по обороту продаж"
        else:
            question = "Сравни " if len(periods) == 2 else "Посчитай "
            question += {"receipts": "поступления", "sales": "обороты продаж",
                         "outflows": "расходы денежных средств", "net-flow": "чистый денежный поток"}[args.metric]
        if direction_text:
            question += f" по направлению «{direction_text}»"
        question += " " + " и ".join(spans)
        requests = [{"organization_text": None, "direction_text": direction_text,
                     "counterparty_text": None, "period_text": span, "as_of_text": None} for span in spans]
    question += "."
    if args.chart:
        question += " Построй " + ("столбчатую" if args.chart == "bar" else "линейную") + " диаграмму."
    intent = {"status": "query", "message": "", "metric_id": metric_id,
              "operation": operation, "group_by": ["counterparty_id"] if args.by_counterparty else [], "limit": limit,
              "time_grain": "none", "chart": args.chart, "currency": None,
              "requests": requests}
    return question, intent


async def check(args):
    selected_organization = args.organization
    operation = OPERATIONS[args.metric]
    is_balance = operation in BALANCE_METRICS
    cash_balance = operation == "get_cash_balance"
    if args.compare_as_of is not None and not cash_balance:
        raise ValueError("Параметр --compare-as-of доступен только для cash-balance.")
    if selected_organization is not None and (is_balance or operation in CASH_METRICS):
        try:
            selected_organization = str(UUID(selected_organization.strip()))
        except ValueError:
            raise ValueError("Укажите UUID организации или уберите параметр --organization.") from None
    if is_balance or cash_balance:
        points = checked_balance_dates(args)
        periods = []
        metric_id = CASH_BALANCE_METRIC_ID if cash_balance else BALANCE_METRICS[operation]
    else:
        periods = checked_periods(args)
        metric_id = CASH_METRICS.get(operation, METRIC_ID if args.metric == "receipts" else SALES_METRIC_ID)
    limit = (args.limit or 5) if args.metric == "top" else None
    direction_text = args.direction.strip() if args.direction else None
    if args.metric == "receipts" and direction_text is None:
        direction_text = "Разработка ПО"
    backend = OneCDataBackend(args.url, os.environ.get("ONEC_DATA_TOKEN", ""))
    try:
        context = await backend.context(uuid4().hex, allow_demo_metrics=args.allow_demo)
        if metric_id not in context.allowed_metric_ids:
            raise BackendError("METRIC_NOT_FOUND", "Метрика недоступна в каталоге сервиса 1С.")
        definition = (await backend.call("get_metric_definition", {"metric_id": metric_id}, context=context, timeout=60)).data
        if definition.get("metric_id") != metric_id or operation not in definition.get("supported_tools", []):
            raise BackendError("UNSUPPORTED_OPERATION", "В каталоге 1С отсутствует запрошенная операция.")
        if is_balance and (definition.get("entity_name") != BALANCE_REGISTERS[metric_id]
                           or definition.get("function") != "Balance" or definition.get("time_kind") != "as_of"):
            raise BackendError("INVALID_DEFINITION", "В каталоге не совпадает регистр или тип среза задолженности.")
        if operation in CASH_METRICS and (
                definition.get("entity_name") != (CASH_BALANCE if cash_balance else MOVEMENTS)
                or definition.get("function") != ("Balance" if cash_balance else None)
                or definition.get("time_kind") != ("as_of" if cash_balance else "period")
                or definition.get("required_filters") != CASH_FILTERS[operation]):
            raise BackendError("INVALID_DEFINITION", "В каталоге не совпадает методика денежной метрики.")
        direction = None
        if direction_text:
            lookup = await backend.call("resolve_dimension", {"dimension": "direction", "query": direction_text}, context=context, timeout=60)
            if not isinstance(lookup.data, list) or lookup.complete is not True or len(lookup.data) != 1:
                raise ValueError("Направление отсутствует или неоднозначно")
            direction = lookup.data[0]
            if (operation in CASH_METRICS and direction_text.casefold() != direction["id"]
                    and normalized(direction_text) != normalized(direction["name"])):
                raise ValueError("Укажите полное название направления или UUID.")
        counterparty = await resolve_counterparty(backend, context, args.counterparty) if args.counterparty else None
        question, intent = control_question(args, periods, direction_text, metric_id, operation, limit, counterparty)
        if cash_balance:
            selections = [{"as_of": point} for point in points]
            query_info = {"as_of": points[0], "as_of_dates": points}
        elif is_balance:
            selections = [{"as_of": points[0], "counterparty_ids": [counterparty["id"]] if counterparty else [],
                           "group_by": intent["group_by"]}]
            query_info = {"as_of": points[0], "counterparty": counterparty, "group_by": intent["group_by"]}
        else:
            options = {"filters": {}}
            if operation in CASH_METRICS:
                options = {"direction_id": direction["id"] if direction else None}
            elif args.metric == "receipts":
                options["direction_id"] = direction["id"]
            elif direction:
                options["filters"]["direction_id"] = direction["id"]
            if args.metric == "sales":
                options["group_by"] = []
            elif args.metric == "top":
                options["limit"] = limit
            selections = [{"period": period, **options} for period in periods]
            query_info = {"direction": direction, "period": periods[0], "periods": periods}
        organizations = [row for row in backend.bootstrap_info["organizations"]
                         if selected_organization is None or row["id"] == selected_organization]
        if not organizations:
            raise ValueError("Доступная организация не найдена")
        results = []
        for organization in organizations:
            parameters = [{"metric_id": metric_id, "organization_id": organization["id"], **selection}
                          for selection in selections]
            direct = [await backend.call(operation, arguments, context=context, timeout=60)
                      for arguments in parameters]
            if any(read.complete is not True for read in direct):
                raise BackendError("INCOMPLETE_DATA", "Прямое чтение вернуло неполную выборку.")
            if operation in CASH_METRICS:
                for read, arguments in zip(direct, parameters):
                    verify_cash_read(read, arguments, operation, definition)
            elif is_balance:
                balance_check = await check_balance_groups(backend, context, parameters[0], direct[0], operation, definition)
                if args.chart and balance_check["groups_checked"] > 24:
                    raise ValueError("На диаграмме можно показать до 24 контрагентов. Уберите --chart или уточните отбор.")
            elif args.metric == "top":
                grouping = {key: value for key, value in parameters[0].items() if key != "limit"}
                grouping["group_by"] = ["counterparty_id"]
                grouped = await backend.call("get_sales_turnovers", grouping, context=context, timeout=60)
                verify_ranking(direct[0], grouped, limit)
            plan = {
                "metric_id": metric_id, "organization_id": organization["id"],
                "semantic_version": definition["semantic_version"], "catalog_version": definition["catalog_version"],
                "steps": [{"step_id": f"{args.metric.replace('-', '_')}_{index}", "tool": operation, "arguments": arguments}
                          for index, arguments in enumerate(parameters, 1)],
            }

            def control_model():
                return CheckIntentPlanner(intent=intent) if args.planner_mode == "structured" else CheckPlanner(plan=plan)

            result = await AnalyticsAgent(control_model(), backend, settings=AgentSettings(planner_mode=args.planner_mode)).arun(
                question, context, current_date=date.today(),
                selected_organization_id=organization["id"],
            )
            checks = {"operation": operation, "mode": args.planner_mode, "chart": args.chart,
                      "direction_name": direction["name"] if direction else None}
            verify_path(result, direct, parameters, **checks)
            with (patch.object(settings, "agent_planner_mode", args.planner_mode),
                  patch.object(settings, "analytics_backend", "onec"),
                  patch.object(settings, "onec_data_url", args.url),
                  patch.object(settings, "onec_data_token", os.environ.get("ONEC_DATA_TOKEN", "")),
                  patch.object(settings, "onec_allow_demo_metrics", args.allow_demo),
                  patch("backend.integrations.agent_service.create_qwen_model", side_effect=control_model)):
                integrated = await AgentService().run(question, organization_id=organization["id"], history="")
            verify_path(integrated, direct, parameters, **checks)
            first = direct[0]
            report = {"organization": organization, "data": first.data, "stats": first.stats,
                "sources": first.sources, "warnings": list(dict.fromkeys([*first.warnings, *integrated.warnings])), "agent_status": result.status,
                "backend_integration_status": integrated.status, "verification": integrated.verification,
                "comparisons": integrated.comparisons, "charts": integrated.charts}
            if is_balance:
                report["balance_check"] = balance_check
            else:
                time_key = "as_of" if cash_balance else "period"
                report[time_key + "_results"] = [
                    {time_key: arguments[time_key], "data": read.data, "stats": read.stats,
                     "sources": read.sources, "warnings": read.warnings} for arguments, read in zip(parameters, direct)]
            if args.metric == "top":
                report["ranking_check"] = {"status": "passed", "limit": limit,
                                           "groups_checked": len(grouped.data["rows"])}
            results.append(report)
        with localcontext() as decimal_context:
            decimal_context.prec = 50
            values = [Decimal(row["data"]["total"]) for row in results if row["data"]["total"] is not None]
            total = str(sum(values, Decimal(0))) if values else None
        return {"status": "ok", "planner": "Контрольное намерение, без вызова внешней LLM" if args.planner_mode == "structured" else "Контрольный план, без вызова внешней LLM",
                "planner_mode": args.planner_mode, "metric_id": metric_id, "operation": operation,
                **query_info, "results": results, "total_across_checked_organizations": total}
    finally:
        await backend.close()


def create_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8011")
    parser.add_argument("--start", help="Начало периода, по умолчанию 2025-01-01")
    parser.add_argument("--end-exclusive", help="Исключающая граница периода, по умолчанию 2025-02-01")
    parser.add_argument("--metric", choices=tuple(OPERATIONS), default="receipts",
                        help="Поступления (receipts), выбытия денег (outflows), чистый поток (net-flow), "
                             "остаток денег (cash-balance), продажи (sales), рейтинг (top), задолженность "
                             "покупателей (balances) или перед поставщиками (payables)")
    parser.add_argument("--as-of", help="Дата среза ГГГГ-ММ-ДД на начало дня по Москве для balances, payables и cash-balance")
    parser.add_argument("--compare-as-of", help="Вторая дата среза ГГГГ-ММ-ДД для сравнения денежных остатков")
    parser.add_argument("--counterparty", help="Полное название или UUID покупателя либо поставщика")
    parser.add_argument("--by-counterparty", action="store_true", help="Разбить задолженность по контрагентам")
    parser.add_argument("--limit", type=int, help="Длина топа от 1 до 100, по умолчанию 5")
    parser.add_argument("--direction", help="Название направления или UUID. Для поступлений по умолчанию «Разработка ПО», "
                        "для продаж, топа, выбытий и чистого потока — все направления.")
    parser.add_argument("--organization")
    parser.add_argument("--allow-demo", action="store_true", help="Явно разрешить демонстрационную методику")
    parser.add_argument("--planner-mode", choices=("structured", "tools"), default="structured")
    parser.add_argument("--compare-start", help="Начало второго периода сравнения, включительно")
    parser.add_argument("--compare-end-exclusive", help="Окончание второго периода, не включительно")
    parser.add_argument("--chart", choices=("bar", "line"), help="Проверить график в режиме structured")
    return parser


def main(argv=None):
    load_dotenv(Path.cwd() / ".env", override=False)
    parser = create_parser()
    try:
        report = asyncio.run(check(parser.parse_args(argv)))
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except BackendError as exc:
        message = f"{exc.code}: {exc}"
        if exc.details:
            message += "\nДиагностика: " + json.dumps(exc.details, ensure_ascii=False)
        if exc.code == "API_UNAVAILABLE":
            message += (
                "\nВ отдельном терминале из корня проекта запустите сервис:\n"
                ".venv/bin/python -m services.onec_data\n"
                "Введите пароль OData и дождитесь сообщения Uvicorn running.\n"
                "Оставьте этот терминал открытым и повторите проверку во втором терминале."
            )
        parser.exit(1, message + "\n")
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
