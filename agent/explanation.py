"""Краткое объяснение выполненных шагов на основании фактических ответов инструментов."""


CASH_METHODS = {
    "get_cash_outflows": "Сумма активных движений вида «Выбытие» за период.",
    "get_net_cash_flow": "Поступления минус выбытия за период по активным движениям.",
    "get_cash_balance": "Сумма остатков по всем банковским счетам с учётом знака.",
}


def _method(record):
    source = record["sources"][0]
    filters = source.get("mandatory_filters", {})
    if record["tool"] in CASH_METHODS:
        return CASH_METHODS[record["tool"]]
    if filters.get("posted"):
        action = "Сумма проведённых операций в " + filters.get("currency", record["data"]["unit"])
    elif record["tool"] == "get_cash_receipts_by_direction":
        action = "Сумма активных движений вида «Поступление»"
    elif record["tool"] in {"get_sales_turnovers", "get_top_counterparties"}:
        action = "Сумма активных движений продаж с учётом знака"
    elif source.get("function") == "Balance":
        action = "Учтены положительные остатки по договорам без зачёта авансов"
    else:
        action = "Сумма положительных остатков по последнему доступному срезу"
    if record["tool"] == "get_top_counterparties":
        return f"{action}. Контрагенты отсортированы по убыванию оборота, список ограничен (топ-{record['arguments']['limit']})."
    dimensions = {"counterparty_id": "контрагентам", "direction_id": "направлениям"}
    groups = record["arguments"].get("group_by", [])
    if groups:
        action += ". Разбивка по " + " и ".join(dimensions.get(field, field) for field in groups)
    return action + "."


def explanation(records, verification):
    """Группировать одинаковые источники и правила, оставляя объёмы для каждого шага."""
    lines, sources, methods, links = [], [], [], []
    for pos, record in enumerate(records, 1):
        stats = record.get("stats", {})
        if not record.get("sources") or "rows" not in stats:
            continue
        volume = f"Исходных строк - {stats['rows']}"
        if stats.get("cache_hit"):
            volume += " (срез из кэша)"
        for source in record["sources"]:
            entity = source["entity"]
            if source.get("function") == "Balance":
                entity += "/Balance"
            if source.get("amount_field"):
                entity += "." + source["amount_field"]
            sources.append(entity)
            for join in source.get("joins", []):
                if join["method"] == "client_side_join":
                    method = "пакетное соединение"
                    volume += f", строк справочника - {join['rows']}"
                else:
                    method = "справочник из кэша"
                links.append(f"{method} по `{join['from']}` → `{join['entity']}.{join['to']}`")
        methods.append(_method(record))
        lines.append(f"- Шаг {pos}. {volume}." if len(records) > 1 else volume + ".")
    if not lines:
        return ""
    section = ["**Как посчитано**", "Источник - " + ", ".join(f"`{name}`" for name in dict.fromkeys(sources)) + ".",
               *dict.fromkeys(methods), "\n".join(lines)]
    if links:
        section.append("Связи - " + ", ".join(dict.fromkeys(links)) + ".")
    if (verification or {}).get("compared_steps"):
        section.append("Общие обороты по шагам с одинаковыми отборами совпали.")
    elif (verification or {}).get("status") == "passed":
        if verification["checks"]["table_totals"] and all(len(r["data"]["rows"]) > 1 for r in records):
            section.append("Сумма по группам совпала с итогом.")
        elif any(r["tool"] == "get_net_cash_flow" and r["data"]["rows"] for r in records):
            section.append("Итог сверен с разностью поступлений и выбытий.")
    return "\n\n".join(section)


def visible_warnings(warnings):
    # Эти сообщения уже показаны непосредственно у пустых результатов.
    repeated = {
        "Выборка пуста. Отсутствие данных не подтверждает нулевой итог.",
        "Выборка пуста; отсутствие данных не подтверждает нулевой итог.",
        "На дату среза записей нет. Отсутствие данных не подтверждает нулевой итог.",
        "Остатки получены, положительных остатков по договорам нет.",
    }
    details = (
        "Суммируются положительные остатки по договорам без зачёта авансов. ",
        "Показан оборот продаж по активным движениям. ",
        "Учтены все банковские счета организации, включая отрицательные остатки. ",
        "Срез на начало дня по Москве. ",
    )
    texts = []
    for warning in warnings:
        if warning in repeated:
            continue
        for detail in details:
            warning = warning.replace(detail, "")
        texts.append(warning)
    return list(dict.fromkeys(texts))
