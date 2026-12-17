"""Проверка результатов и подготовка данных для диаграмм без исполнения кода модели."""
import re
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal, localcontext
from itertools import combinations
from uuid import UUID

from services.onec_data.models import (
    BALANCE_METRICS, BALANCE_REGISTERS, CASH_BALANCE, CASH_BALANCE_METRIC_ID,
    CATALOGS, MOVEMENTS, NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID,
)
from tools._runtime import canonical, semantic_source_fields
from .explanation import CASH_METHODS, explanation, visible_warnings


TITLES = {"get_cash_receipts_by_direction": "Поступления денег", "get_sales_turnovers": "Обороты продаж",
          "get_top_counterparties": "Топ контрагентов по обороту продаж", "get_customer_balances": "Задолженность покупателей",
          "get_supplier_balances": "Задолженность перед поставщиками", "get_cash_outflows": "Расходы денежных средств",
          "get_net_cash_flow": "Чистый денежный поток", "get_cash_balance": "Остаток денежных средств"}

def cash_source_matches(record, source):
    """Проверить регистр и параметры 1С независимо от полученных сумм."""
    tool, args = record["tool"], record["arguments"]
    if (not isinstance(source, dict) or source.get("kind") != "odata"
            or source.get("organization_id") != args["organization_id"]
            or source.get("direction_id") != args.get("direction_id")):
        return False
    filters = source.get("mandatory_filters")
    if tool == "get_cash_balance":
        return (args.get("metric_id") == CASH_BALANCE_METRIC_ID and source.get("entity") == CASH_BALANCE
                and source.get("function") == "Balance" and source.get("timezone") == "Europe/Moscow"
                and "period" not in source and source.get("as_of") == args["as_of"] and filters == {}
                and source.get("dimensions") == ["Организация", "БанковскийСчет"])
    outflows = tool == "get_cash_outflows"
    expected = {"active": True, "movement_kind": "Выбытие"} if outflows else {"active": True}
    return (args.get("metric_id") == (OUTFLOWS_METRIC_ID if outflows else NET_FLOW_METRIC_ID)
            and "as_of" not in source and "function" not in source
            and source.get("entity") == MOVEMENTS and source.get("period") == args["period"]
            and filters == expected and filters["active"] is True)


def verify_cash(plan, record):
    """Проверить единый итог по организации, включая отрицательный поток и пустой срез."""
    args, data = record["arguments"], record["data"]
    if len(record["sources"]) != 1 or not cash_source_matches(record, record["sources"][0]):
        raise ValueError("Источник не соответствует денежной метрике")
    if any(record["sources"][0].get(key) != plan[key] for key in ("semantic_version", "catalog_version")):
        raise ValueError("Версия денежной метрики отличается от принятого плана")
    total, rows, count = data["total"], data["rows"], record["stats"]["rows"]
    if type(count) is not int or count < 0 or data["unit"] != "ед. учёта":
        raise ValueError("Некорректная единица или число денежных строк")
    if not count:
        if rows or total is not None:
            raise ValueError("Пустая выборка выдана за известный итог")
        if record["tool"] == "get_net_cash_flow" and (data["inflows"] is not None or data["outflows"] is not None):
            raise ValueError("Пустая выборка содержит суммы денежных движений")
        return
    if (len(rows) != 1 or rows[0]["value"] != total or rows[0].get("organization_id") != args["organization_id"]
            or rows[0].get("direction_id") != args.get("direction_id")):
        raise ValueError("Строка денежного итога не соответствует отбору")
    if record["tool"] == "get_net_cash_flow":
        amounts = (data["inflows"], data["outflows"])
        if any(not isinstance(value, str) or not re.fullmatch(r"-?\d{1,28}\.\d{2}", value, re.ASCII) for value in amounts):
            raise ValueError("Некорректные составляющие денежного потока")
        with localcontext() as context:
            context.prec = 50
            if Decimal(amounts[0]) - Decimal(amounts[1]) != Decimal(total):
                raise ValueError("Чистый поток расходится с разностью поступлений и выбытий")


def group_fields(record):
    if record["tool"] == "get_top_counterparties":
        return ["counterparty_id"]
    return record["arguments"].get("group_by", [])


def verify_sales(record):
    """Проверить фильтры, состав групп и порядок итогов по выбранным контрагентам."""
    args, rows = record["arguments"], record["data"]["rows"]
    ranking = record["tool"] == "get_top_counterparties"
    groups, filters = group_fields(record), args.get("filters", {})
    require_rank = ranking and any(source.get("kind") == "odata" for source in record["sources"])
    if ranking and len(rows) > args["limit"]:
        raise ValueError("Размер рейтинга превышает запрошенный")
    seen = set()
    previous = None
    for position, row in enumerate(rows, 1):
        key = tuple(row.get(field) for field in groups)
        if any(not isinstance(value, str) or not value.strip() for value in key) or key in seen:
            raise ValueError("Пустая или повторная группа продаж")
        seen.add(key)
        if any(field in filters and row[field] != filters[field] for field in groups):
            raise ValueError("Группа продаж не соответствует отбору")
        if ranking:
            if (require_rank or "rank" in row) and (type(row.get("rank")) is not int or row["rank"] != position):
                raise ValueError("Неверное место в рейтинге")
            if not isinstance(row.get("counterparty_name"), str) or not row["counterparty_name"].strip():
                raise ValueError("В рейтинге отсутствует имя контрагента")
            value = Decimal(row["value"])
            if previous and (value > previous[0] or (value == previous[0] and key < previous[1])):
                raise ValueError("Нарушена сортировка рейтинга")
            previous = value, key
    for source in record["sources"]:
        if canonical(source.get("filters")) != canonical(filters):
            raise ValueError("Фильтры продаж не соответствуют плану")
        if source.get("kind") != "synthetic" and (
                source.get("group_by") != groups or source.get("limit") != args.get("limit")):
            raise ValueError("Группировка или размер рейтинга не соответствуют плану")


def verify_balances(record):
    """Сверить состав остатков с планом и правилами виртуальной таблицы 1С."""
    args, data = record["arguments"], record["data"]
    groups, selected = args.get("group_by", []), args.get("counterparty_ids", [])
    if not record["sources"]:
        raise ValueError("Отсутствует источник остатков")
    for source in record["sources"]:
        if (not isinstance(source, dict) or source.get("kind") != "odata" or source.get("function") != "Balance"
                or source.get("as_of") != args["as_of"] or source.get("organization_id") != args["organization_id"]
                or source.get("counterparty_ids") != selected or source.get("group_by") != groups):
            raise ValueError("Источник остатков не соответствует срезу, отбору или группировке")
        if args["metric_id"] in BALANCE_REGISTERS and (
                BALANCE_METRICS.get(record["tool"]) != args["metric_id"]
                or source.get("entity") != BALANCE_REGISTERS[args["metric_id"]] or source.get("timezone") != "Europe/Moscow"
                or source.get("dimensions") != ["Организация", "Контрагент", "Договор"]
                or source.get("mandatory_filters") != {"positive_contract_balances": True}):
            raise ValueError("Источник не соответствует методике остатков по договорам")
    count = record["stats"]["rows"]
    total, rows = data.get("total"), data["rows"]
    if type(count) is not int or count < len(rows):
        raise ValueError("Некорректное число исходных остатков")
    if not count:
        if rows or total is not None:
            raise ValueError("При отсутствии записей остаток неизвестен")
        return
    if total is None or Decimal(total) < 0:
        raise ValueError("Неверный итог положительных остатков")
    if not groups:
        if len(rows) != 1 or rows[0]["value"] != total or "counterparty_id" in rows[0]:
            raise ValueError("Ожидался один итог по договорам")
        return
    if groups != ["counterparty_id"]:
        raise ValueError("Неверная группировка задолженности")
    seen = set()
    for row in rows:
        key, name = row.get("counterparty_id"), row.get("counterparty_name")
        if (not isinstance(key, str) or str(UUID(key)) != key or key in seen or (selected and key not in selected)
                or not isinstance(name, str) or not name.strip() or Decimal(row["value"]) <= 0):
            raise ValueError("Неверная группа задолженности по контрагенту")
        seen.add(key)
    with localcontext() as context:
        context.prec = 50
        if sum(Decimal(row["value"]) for row in rows) != Decimal(total):
            raise ValueError("Сумма задолженности по контрагентам расходится с итогом")


def _verify_joins(record, source, definition):
    """Сверить фактическое обогащение строк с картой связей и счётчиками API."""
    groups = group_fields(record) if record["data"]["rows"] else []
    expected = {CATALOGS[group.removesuffix("_id")] for group in groups}
    for group in groups:
        name = group.removesuffix("_id") + "_name"
        if any(not isinstance(row.get(name), str) or not row[name].strip() for row in record["data"]["rows"]):
            raise ValueError("Отсутствует название группы из справочника")
    joins = source.get("joins", [])
    if not isinstance(joins, list) or len(joins) != len(expected):
        raise ValueError("Неполная информация о связях результата")
    links = {item["target"]: item for item in definition["relationships"]}
    stats = record["stats"]
    joined_rows = joined_pages = 0
    for join in joins:
        if not isinstance(join, dict) or join.get("entity") not in expected:
            raise ValueError("Посторонняя или повторная связь")
        entity = join["entity"]
        expected.remove(entity)
        link = links.get(entity)
        method = "catalog_cache" if entity == CATALOGS["direction"] else "client_side_join"
        if (not link or join.get("method") != method or join.get("from") != link["from_key"]
                or join.get("to") != link["to_key"]):
            raise ValueError("Связь не соответствует справочнику метрики")
        if method == "client_side_join":
            joined_rows, joined_pages = join.get("rows"), join.get("pages")
            if (type(joined_rows) is not int or type(joined_pages) is not int
                    or not 0 <= joined_rows <= len(record["data"]["rows"])
                    or joined_pages < 0 or (joined_rows and not joined_pages)):
                raise ValueError("Некорректный объём справочника")
    if (type(stats.get("join_rows", 0)) is not int or type(stats.get("join_pages", 0)) is not int
            or stats.get("join_rows", 0) != joined_rows or stats.get("join_pages", 0) != joined_pages):
        raise ValueError("Расхождение статистики соединения")


def _cross_check_sales(records):
    """Сверить отдельные расчёты одного среза, когда оба уже входят в план."""
    def ranked_values(record):
        return [(Decimal(row["value"]).copy_negate(), row["counterparty_id"]) for row in record["data"]["rows"]]

    pairs = []
    sales = [r for r in records if r["tool"] in {"get_top_counterparties", "get_sales_turnovers"}]
    for left, right in combinations(sales, 2):
        a, b = left["arguments"], right["arguments"]
        if a["period"] != b["period"] or a.get("filters", {}) != b.get("filters", {}):
            continue
        # Организацию, источник, версии и единицу уже сверили с единым планом.
        if left["stats"]["rows"] != right["stats"]["rows"]:
            raise ValueError("Не совпало число движений одного среза")
        if not left["stats"]["rows"]:
            continue
        if Decimal(left["data"]["total"]) != Decimal(right["data"]["total"]):
            raise ValueError("Общие обороты по одному отбору расходятся")
        top, full = (left, right) if left["tool"] == "get_top_counterparties" else (right, left)
        if (top["tool"] == "get_top_counterparties" and full["tool"] == "get_sales_turnovers"
                and group_fields(full) == ["counterparty_id"]):
            if ranked_values(top) != sorted(ranked_values(full))[:top["arguments"]["limit"]]:
                raise ValueError("Рейтинг не соответствует полной группировке по контрагентам")
        pairs.append([left["step_id"], right["step_id"]])
    return pairs


def verify_results(plan, records, catalog, *, base_id=None):
    checks = {"complete": True, "decimal_format": True, "units": True, "source_parameters": True, "table_totals": True}
    if not records or len(records) != len(plan["steps"]) or len({r.get("step_id") for r in records}) != len(records):
        raise ValueError("Отсутствуют результаты шагов")
    definition = catalog[plan["metric_id"]]
    if any(definition[key] != plan[key] for key in ("metric_id", "catalog_version", "semantic_version")):
        raise ValueError("Версия определения отличается от принятого плана")
    source_fields = semantic_source_fields(definition)
    origins = set()
    for step, record in zip(plan["steps"], records, strict=True):
        if (any(record.get(key) != step[key] for key in ("step_id", "tool"))
                or not isinstance(record.get("arguments"), dict)
                or canonical(record.get("arguments")) != canonical(step["arguments"])
                or record["tool"] not in definition["supported_tools"]
                or any(record["arguments"].get(key) != plan[key] for key in ("metric_id", "organization_id"))):
            raise ValueError("Результат не соответствует шагу принятого плана")
        if record.get("complete") is not True:
            raise ValueError("Неполная выборка")
        data, args = record["data"], record["arguments"]
        if not isinstance(data, dict):
            raise ValueError("Некорректный результат")
        rows = data.get("rows")
        if ("total" not in data or not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
                or not isinstance(data.get("unit"), str) or not data["unit"]):
            raise ValueError("Некорректная таблица/единица")
        if data["unit"] != definition["unit"]:
            raise ValueError("Единица не соответствует определению метрики")
        values = [row.get("value") for row in rows] + ([data["total"]] if data.get("total") is not None else [])
        if any(not isinstance(value, str) or not re.fullmatch(r"-?\d{1,28}(\.\d{1,2})?", value, re.ASCII) for value in values):
            raise ValueError("Неточные числовые значения")
        stats = record.get("stats")
        if (not isinstance(stats, dict) or type(stats.get("rows")) is not int or stats["rows"] < len(rows)
                or stats.get("truncated") or (source_fields and (type(stats.get("pages")) is not int or stats["pages"] < 1))):
            raise ValueError("Некорректное число исходных строк или неполный результат")
        balance = record["tool"] in BALANCE_METRICS and (
            args["metric_id"] in BALANCE_REGISTERS or definition.get("approval") == "demo")
        if not balance and not rows and (data["total"] is not None or stats["rows"]):
            raise ValueError("Пустой результат не соответствует числу строк или итогу")
        if rows and data.get("total") is None:
            raise ValueError("Нет итога")
        ranking = record["tool"] == "get_top_counterparties"
        # Если групп меньше лимита или у каждой исходной строки своя группа, виден весь оборот.
        if not balance and rows and (not ranking or len(rows) < args["limit"] or len(rows) == stats["rows"]):
            with localcontext() as context:
                context.prec = 50
                if sum((Decimal(row["value"]) for row in rows), Decimal(0)) != Decimal(data["total"]):
                    raise ValueError("Сумма таблицы расходится с итогом")
        if ranking:
            checks["ranking_is_subset"] = True
            checks["table_totals"] = None  # Общий оборот включает строки за пределами top-N.
        sources = record.get("sources", [])
        if not isinstance(sources, list) or not sources:
            raise ValueError("Отсутствуют источники")
        # Каждый текущий расчёт работает с единственным регистром. Справочники указаны в joins.
        if source_fields and len(sources) != 1:
            raise ValueError("Ожидался один первичный источник 1С на шаг")
        for source in sources:
            if not isinstance(source, dict) or source.get("kind") not in {"odata", "synthetic"}:
                raise ValueError("Источник неструктурирован")
            origins.add((source["kind"], source.get("base_id")))
            for key in ["organization_id", "direction_id", "period", "as_of"]:
                if source.get(key) != args.get(key):
                    raise ValueError("Источник не соответствует плану")
            if (source.get("catalog_version") != plan["catalog_version"] or
                    source.get("semantic_version") != plan["semantic_version"] or
                    not source_fields.items() <= source.items() or
                    source.get("entity") != definition["entity_name"] or
                    canonical(source.get("mandatory_filters")) != canonical(definition["required_filters"])):
                raise ValueError("Источник не соответствует определению метрики")
            if source_fields:
                if (source["kind"] != "odata" or any(
                        not isinstance(source.get(k), str) or not source[k].strip()
                        for k in ("base_id", "retrieved_at", "aggregation"))
                        or (base_id is not None and source["base_id"] != base_id)
                        or source.get("function") != definition.get("function")
                        or ("cache_hit" in stats and (type(stats["cache_hit"]) is not int
                            or stats["cache_hit"] not in (0, 1) or source.get("cache_hit") is not bool(stats["cache_hit"])))
                        or (ranking and source.get("order_by") != ["value desc", "counterparty_id asc"])):
                    raise ValueError("Неполные или неверные параметры источника 1С")
                _verify_joins(record, source, definition)
        if record["tool"] in {"get_sales_turnovers", "get_top_counterparties"}:
            verify_sales(record)
        elif record["tool"] in CASH_METHODS:
            verify_cash(plan, record)
        elif record["tool"] == "get_cash_receipts_by_direction" and rows:
            if len(rows) != 1 or any(rows[0].get(key) != args[key] for key in ("organization_id", "direction_id")
                                     if source_fields or key in rows[0]):
                raise ValueError("Итог поступлений не соответствует отбору")
        elif balance:
            verify_balances(record)
    if len(origins) != 1:
        raise ValueError("В одном плане смешаны источники разных баз")
    pairs = _cross_check_sales(records)
    checks["cross_step_totals"] = True if pairs else None
    return {"status": "passed", "checks": checks, "compared_steps": pairs}


def number(value):
    return format(Decimal(value), ",.2f").replace(",", " ").replace(".", ",")


def label(kind, key, labels):
    return (labels.get(kind) or {}).get(key) or key


def counterparty_labels(rows, names=None) -> dict[str, str]:
    """Различить одноимённых контрагентов во всех шагах, сохранив исходные строки."""
    by_id = dict(names or {})
    for row in rows:
        key, name = row.get("counterparty_id"), row.get("counterparty_name")
        if key and isinstance(name, str) and name:
            by_id[key] = name
    normalized = {key: " ".join(name.casefold().split()) for key, name in by_id.items()}
    counts = Counter(normalized.values())
    return {key: f"{name} ({key})" if counts[normalized[key]] > 1 else name for key, name in by_id.items()}


def _display_labels(records, labels):
    labels = labels or {}
    directions = dict(labels.get("direction") or {})
    for record in records:
        for source in record.get("sources", []):
            if source.get("direction_id") and source.get("direction_name"):
                directions.setdefault(source["direction_id"], source["direction_name"])
    rows = (row for record in records for row in record["data"]["rows"])
    return {**labels, "direction": directions, "counterparty": counterparty_labels(rows, labels.get("counterparty"))}


def period_label(arguments):
    if "period" in arguments:
        period = arguments["period"]
        start = date.fromisoformat(period["start"])
        end = date.fromisoformat(period["end_exclusive"]) - timedelta(days=1)
        return start.strftime("%d.%m.%Y") + " - " + end.strftime("%d.%m.%Y")
    return arguments.get("as_of", "")


def row_label(row, labels, groups):
    parts = []
    for field in groups:
        kind = field.removesuffix("_id")
        name = row.get(kind + "_name")
        if kind == "counterparty":
            name = labels.get(kind, {}).get(row[field], name)
        parts.append(name or label(kind, row[field], labels))
    return " / ".join(parts) or "Итог"


def selected_labels(args, labels):
    selected = {}
    for kind in ("direction", "counterparty"):
        field = kind + "_id"
        key = args.get(field) or args.get("filters", {}).get(field)
        if key:
            selected[field] = label(kind, key, labels)
    if args.get("counterparty_ids"):
        selected["counterparty_id"] = ", ".join(label("counterparty", key, labels) for key in args["counterparty_ids"])
    return selected


def answer(plan, records, comparisons, labels, warnings, *, verification=None):
    labels = _display_labels(records, labels)
    sections = []
    for position, record in enumerate(records, 1):
        data, args = record["data"], record["arguments"]
        header = f"{position}. " if len(records) > 1 else ""
        lines = ["**" + header + TITLES[record["tool"]] + "**",
                 "Организация: " + label("organization", args["organization_id"], labels)]
        for field, name in selected_labels(args, labels).items():
            lines.append(("Направление: " if field == "direction_id" else "Контрагент: ") + name)
        balance = record["tool"] in BALANCE_METRICS and any(
            source.get("kind") == "odata" for source in record.get("sources", []))
        if balance or record["tool"] == "get_cash_balance":
            lines.append("Срез на начало дня по Москве — " + period_label(args)
                         + ". Эта граница соответствует концу предыдущего дня.")
        else:
            lines.append("Период: " + period_label(args))
            if record["tool"] == "get_net_cash_flow" and data["rows"]:
                lines.append("Поступления — " + number(data["inflows"]) + ", выбытия — " + number(data["outflows"])
                             + " " + data["unit"] + ".")
        groups = group_fields(record)
        if (balance or record["tool"] == "get_cash_balance") and data.get("total") is None:
            lines.append("На дату среза записей нет. Отсутствие строк не подтверждает нулевой итог.")
        elif balance and not data["rows"]:
            lines.append("Положительных остатков нет. Итог — **" + number(data["total"]) + " " + data["unit"] + "**")
        elif not data["rows"]:
            lines.append("Данных за выбранный период нет. Отсутствие строк не подтверждает нулевой итог.")
        else:
            ranking = record["tool"] == "get_top_counterparties"
            title = "Оборот по всей выборке" if ranking else "Итог"
            lines.append(title + ": **" + number(data["total"]) + " " + data["unit"] + "**")
            if groups:
                lines += (["", "| Место | Контрагент | Оборот |", "|---:|---|---:|"] if ranking
                          else ["", "| Объект | Значение |", "|---|---:|"])
                for rank, row in enumerate(data["rows"], 1):
                    name = row_label(row, labels, groups).replace("|", "\\|")
                    prefix = f"| {rank} " if ranking else ""
                    lines.append(prefix + "| " + name + " | " + number(row["value"]) + " |")
        sections.append("\n".join(lines) if groups and data["rows"] else "\n\n".join(lines))
    for comparison in comparisons:
        title = ("Разница общих оборотов по двум выборкам" if records[0]["tool"] == "get_top_counterparties"
                 else "Разница первого и второго результатов")
        sections.append(title + ": **" + number(comparison["delta"]) + " " + comparison["unit"]
                        + "**" + (" (" + comparison["percent"] + "%)." if comparison["percent"] is not None else ". Процент к нулевой базе не определён."))
    if details := explanation(records, verification):
        sections.append(details)
    sections.extend("> " + warning for warning in visible_warnings(warnings))
    return "\n\n".join(sections)


def charts(kind, records, labels):
    if not kind:
        return [], []
    labels = _display_labels(records, labels)
    points = []
    for record in records:
        data, args = record["data"], record["arguments"]
        if not data["rows"]:
            continue
        groups = group_fields(record)
        context = []
        if not groups or len(records) > 1:
            context = [name for field, name in selected_labels(args, labels).items() if field not in groups]
            context.append(period_label(args))
        for row in data["rows"]:
            names = [row_label(row, labels, groups)] if groups else []
            points.append({"label": " / ".join(names + context), "value": row["value"], "step_id": record["step_id"]})
    if not points:
        if any(record["tool"] in BALANCE_METRICS and record["data"].get("total") is not None
               for record in records):
            return [], ["График не построен. Нет контрагентов с положительными остатками."]
        return [], ["График не построен: данных нет; нулевые значения не добавлялись."]
    if len(points) > 24 or (kind == "line" and len(points) < 2):
        return [], ["Для графика нужно от двух до 24 точек (для столбчатой диаграммы допустима одна)."]
    return [{"type": kind, "title": TITLES[records[0]["tool"]], "unit": records[0]["data"]["unit"],
             "points": points, "source_steps": list(dict.fromkeys(p["step_id"] for p in points))}], []
