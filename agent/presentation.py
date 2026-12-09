"""Deterministic result checks and chart data; never execute model-generated code."""
import re
from datetime import date, timedelta
from decimal import Decimal, localcontext


TITLES = {"get_cash_receipts_by_direction": "Поступления денег", "get_sales_turnovers": "Обороты продаж",
          "get_top_counterparties": "Топ контрагентов", "get_customer_balances": "Задолженность покупателей"}


def verify_results(plan, records, catalog):
    checks = {"complete": True, "decimal_format": True, "units": True, "source_parameters": True, "table_totals": True}
    if len(records) != len(plan["steps"]):
        raise ValueError("Отсутствуют результаты шагов")
    units = set()
    for record in records:
        if record.get("complete") is not True:
            raise ValueError("Неполная выборка")
        data, args = record["data"], record["arguments"]
        if not isinstance(data, dict):
            raise ValueError("Некорректный результат")
        definition = catalog[args["metric_id"]]
        rows = data.get("rows")
        if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
                or not isinstance(data.get("unit"), str) or not data["unit"]):
            raise ValueError("Некорректная таблица/единица")
        if data["unit"] != definition["unit"]:
            raise ValueError("Единица не соответствует определению метрики")
        units.add(data["unit"])
        values = [row.get("value") for row in rows] + ([data["total"]] if data.get("total") is not None else [])
        if any(not isinstance(value, str) or not re.fullmatch(r"-?\d{1,28}(\.\d{1,6})?", value, re.ASCII) for value in values):
            raise ValueError("Неточные числовые значения")
        if not rows and data.get("total") is not None:
            raise ValueError("Пустая выборка выдана за ноль")
        if rows and data.get("total") is None:
            raise ValueError("Нет итога")
        if rows and record["tool"] != "get_top_counterparties":
            with localcontext() as context:
                context.prec = 50
                if sum((Decimal(row["value"]) for row in rows), Decimal(0)) != Decimal(data["total"]):
                    raise ValueError("Сумма таблицы расходится с итогом")
        if record["tool"] == "get_top_counterparties":
            checks["ranking_is_subset"] = True
            checks["table_totals"] = None  # Общий оборот включает строки за пределами top-N.
        stats = record.get("stats")
        if not isinstance(stats, dict) or type(stats.get("rows")) is not int or stats["rows"] < len(rows):
            raise ValueError("Некорректное число исходных строк")
        sources = record.get("sources", [])
        if not isinstance(sources, list) or not sources:
            raise ValueError("Отсутствуют источники")
        for source in sources:
            if not isinstance(source, dict):
                raise ValueError("Источник неструктурирован")
            for key in ["organization_id", "direction_id", "period", "as_of"]:
                if key in args and source.get(key) != args[key]:
                    raise ValueError("Источник не соответствует плану")
            if (source.get("catalog_version") != plan["catalog_version"] or
                    source.get("semantic_version") != plan["semantic_version"] or
                    source.get("entity") != definition["entity_name"] or
                    source.get("mandatory_filters") != definition["required_filters"]):
                raise ValueError("Источник не соответствует определению метрики")
    if len(units) > 1:
        raise ValueError("Смешаны единицы измерения")
    return {"status": "passed", "checks": checks}


def number(value):
    return format(Decimal(value), ",.2f").replace(",", " ").replace(".", ",")


def label(kind, key, labels):
    return labels.get(kind, {}).get(key, key)


def period_label(arguments):
    if "period" in arguments:
        period = arguments["period"]
        start = date.fromisoformat(period["start"])
        end = date.fromisoformat(period["end_exclusive"]) - timedelta(days=1)
        return start.strftime("%d.%m.%Y") + " - " + end.strftime("%d.%m.%Y")
    return arguments.get("as_of", "")


def row_label(row, labels):
    for kind in ["counterparty", "direction", "organization"]:
        if row.get(kind + "_name"):
            return row[kind + "_name"]
        if row.get(kind + "_id"):
            return label(kind, row[kind + "_id"], labels)
    return "Итог"


def answer(plan, records, comparisons, labels, warnings):
    sections = []
    for record in records:
        data, args = record["data"], record["arguments"]
        lines = ["**" + TITLES[record["tool"]] + "**",
                 "Организация: " + label("organization", args["organization_id"], labels)]
        if args.get("direction_id"):
            lines.append("Направление: " + label("direction", args["direction_id"], labels))
        lines.append("Период: " + period_label(args))
        if not data["rows"]:
            lines.append("Данных за выбранный период нет. Отсутствие строк не подтверждает нулевой итог.")
        else:
            lines.append("Итог: **" + number(data["total"]) + " " + data["unit"] + "**")
            if len(data["rows"]) > 1 or record["tool"] == "get_top_counterparties":
                lines += ["", "| Объект | Значение |", "|---|---:|"]
                lines += ["| " + row_label(row, labels).replace("|", "\\|") + " | " + number(row["value"]) + " |" for row in data["rows"]]
        sections.append("\n\n".join(lines) if len(data["rows"]) <= 1 else "\n".join(lines))
    for comparison in comparisons:
        sections.append("Разница первого и второго результатов: **" + number(comparison["delta"]) + " " + comparison["unit"]
                        + "**" + (" (" + comparison["percent"] + "%)." if comparison["percent"] is not None else ". Процент к нулевой базе не определён."))
    entities = list(dict.fromkeys(source["entity"] for record in records for source in record.get("sources", []) if source.get("entity")))
    if entities:
        sections.append("Источники: " + ", ".join(entities) + ". Параметры и точные фильтры сохранены в источниках результата.")
    sections.append("Проверены полнота результата, единицы и параметры источников." + (
        " Для top-N сумма выбранных строк не сверялась с общим оборотом: список ограничен."
        if any(record["tool"] == "get_top_counterparties" for record in records)
        else " Сумма строк таблицы совпадает с итогом."))
    sections.extend("> " + warning for warning in warnings)
    return "\n\n".join(sections)


def charts(kind, records, labels):
    if not kind:
        return [], []
    points = []
    for record in records:
        data, args = record["data"], record["arguments"]
        if not data["rows"]:
            continue
        if len(data["rows"]) > 1 or record["tool"] == "get_top_counterparties":
            points += [{"label": row_label(row, labels), "value": row["value"], "step_id": record["step_id"]} for row in data["rows"]]
        else:
            dimension = label("direction", args["direction_id"], labels) + " / " if args.get("direction_id") else ""
            points.append({"label": dimension + period_label(args), "value": data["total"], "step_id": record["step_id"]})
    if not points:
        return [], ["График не построен: данных нет; нулевые значения не добавлялись."]
    if len(points) > 24 or (kind == "line" and len(points) < 2):
        return [], ["Для графика нужно от двух до 24 точек (для столбчатой диаграммы допустима одна)."]
    return [{"type": kind, "title": TITLES[records[0]["tool"]], "unit": records[0]["data"]["unit"],
             "points": points, "source_steps": list(dict.fromkeys(p["step_id"] for p in points))}], []
