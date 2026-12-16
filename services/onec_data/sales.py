"""Обороты продаж и рейтинг контрагентов по активным движениям регистра 1С."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

from tools import BackendError, BackendResult
from .counterparties import EMPTY_REF, attach_counterparties, reference
from .models import CATALOGS, SALES
from .query import Condition, EntityQuery, compile_query


DIMENSIONS = {"direction_id": "НаправлениеДеятельности_Key", "counterparty_id": "Контрагент_Key"}
CENT = Decimal("0.01")


def sales_query(args, groups, snapshot, scope, limit, amount_field):
    filters = args["filters"]
    if len(set(groups)) != len(groups) or not set(groups) <= DIMENSIONS.keys():
        raise BackendError("INVALID_ARGUMENTS", "Недопустимая группировка продаж.")
    if not filters.keys() <= {"active", *DIMENSIONS} or filters.get("active", True) is not True:
        raise BackendError("INVALID_ARGUMENTS", "Недопустимые фильтры продаж.")
    dimensions = [key for key in DIMENSIONS if key in filters or key in groups]
    if any(CATALOGS[key.removesuffix("_id")] not in scope.allowed_entity_names for key in dimensions):
        raise BackendError("ACCESS_DENIED", "Справочник разреза продаж недоступен.")
    try:
        organization = reference(args["organization_id"])
        selected = {key: reference(filters[key]) for key in dimensions if key in filters}
    except ValueError:
        raise BackendError("INVALID_ARGUMENTS", "Для отбора продаж требуется UUID из справочника.") from None
    if organization not in {row["id"] for row in snapshot["dimensions"]["organization"]}:
        raise BackendError("ACCESS_DENIED", "Организация недоступна.")
    if "direction_id" in selected and selected["direction_id"] not in {row["id"] for row in snapshot["dimensions"]["direction"]}:
        raise BackendError("ACCESS_DENIED", "Направление недоступно.")
    start = datetime.fromisoformat(args["period"]["start"])
    end = datetime.fromisoformat(args["period"]["end_exclusive"])
    if (end - start).days > 366:
        raise BackendError("INVALID_ARGUMENTS", "Период не должен превышать 366 дней.")
    plan = EntityQuery(
        entity_name=SALES, limit=limit, sum_field=amount_field, group_by=[DIMENSIONS[key] for key in groups],
        select=["Period", "Active", "Организация_Key", *(DIMENSIONS[key] for key in dimensions)],
        filters=[
            Condition(field="Period", operator="ge", value=start.isoformat()),
            Condition(field="Period", operator="lt", value=end.isoformat()),
            Condition(field="Организация_Key", value=organization),
            Condition(field="Active", value=True),
            *(Condition(field=DIMENSIONS[key], value=value) for key, value in selected.items()),
        ],
    )
    compiled = compile_query(plan, snapshot["schema"], allowed_entities=frozenset(scope.allowed_entity_names))
    return compiled, start, end, selected


async def aggregate(reader, query, start, end, organization, selected, groups, amount_field):
    identities = set()
    totals = {}
    pages = 0
    async for page in reader.iter_pages(query.entity_name, **query.reader_arguments()):
        pages = page.number
        for row in page.rows:
            try:
                # 1С возвращает Edm.Int64 и строкой, и числом. Приводим ключ до проверки дублей.
                line = row["LineNumber"]
                if not isinstance(line, (int, str)) or not str(line).isascii() or not str(line).isdigit():
                    raise ValueError
                identity = (reference(row["Recorder_Key"]), int(line))
                if (identity in identities or not 0 <= identity[1] < 2 ** 63 or
                        not start <= datetime.fromisoformat(row["Period"]) < end or
                        row["Active"] is not True or reference(row["Организация_Key"]) != organization):
                    raise ValueError
                if any(reference(row[DIMENSIONS[key]]) != value for key, value in selected.items()):
                    raise ValueError
                group = tuple(reference(row[DIMENSIONS[key]]) for key in groups)
                amount = Decimal(str(row[amount_field]))
                if not amount.is_finite() or abs(amount) >= Decimal("1e28") or amount.as_tuple().exponent < -28:
                    raise ValueError
                identities.add(identity)
                totals[group] = totals.get(group, Decimal(0)) + amount
            except (KeyError, ValueError, TypeError, InvalidOperation):
                raise BackendError("INVALID_API_RESPONSE", "Движения продаж не прошли проверку ключей, фильтров или сумм.") from None
    return totals, len(identities), pages


async def calculate_sales(reader, snapshot, request, args, definition):
    ranking = request.operation == "get_top_counterparties"
    groups = ["counterparty_id"] if ranking else args["group_by"]
    budget = min(request.max_rows or reader.settings.odata_max_rows, reader.settings.odata_max_rows)
    amount_field = definition["amount_field"]
    query, start, end, selected = sales_query(args, groups, snapshot, request.context, budget, amount_field)
    warnings = [
        "Демонстрационная методика. Показан оборот продаж по активным движениям. "
        "Валюта и методика признания выручки требуют подтверждения заказчиком.",
        "Даты трактуются как даты учёта 1С в Europe/Moscow. При изменении базы страницы могут различаться.",
    ]
    with localcontext() as precision:
        precision.prec = 64
        amounts, count, pages = await aggregate(reader, query, start, end, args["organization_id"], selected, groups, amount_field)
        total = sum(amounts.values(), Decimal(0)).quantize(CENT, rounding=ROUND_HALF_UP)
        rounded = {key: value.quantize(CENT, rounding=ROUND_HALF_UP) for key, value in amounts.items()}
        if sum(rounded.values(), Decimal(0)) != total:
            raise BackendError("INVALID_API_RESPONSE", "После округления сумма групп расходится с оборотом продаж.")
        if ranking:
            keys = sorted(rounded, key=lambda group: (-rounded[group], group))[:args["limit"]]
        else:
            keys = sorted(rounded)
        rows = [{**dict(zip(groups, key)), "value": format(rounded[key], ".2f")} for key in keys]

    joins = []
    stats = {"rows": count, "pages": pages, "join_rows": 0, "join_pages": 0}
    if not count:
        warnings.append("Выборка пуста; отсутствие данных не подтверждает нулевой итог.")
    elif total == 0:
        warnings.append("В регистре есть движения продаж с нулевым общим итогом.")
    if rows and "counterparty_id" in groups:
        await attach_counterparties(reader, snapshot, request.context, rows, budget - count, stats, joins, warnings)
    if rows and "direction_id" in groups:
        directions = {item["id"]: item["name"] for item in snapshot["dimensions"]["direction"]}
        joins.append({"entity": CATALOGS["direction"], "from": "НаправлениеДеятельности_Key", "to": "Ref_Key",
                      "method": "catalog_cache"})
        for row in rows:
            key = row["direction_id"]
            row["direction_name"] = directions.get(key, "Без направления" if key == EMPTY_REF else f"Направление {key}")
        if any(row["direction_id"] not in directions for row in rows):
            warnings.append("Для части продаж название направления недоступно. Строки сохранены в расчёте.")
    source = {
        "kind": "odata", "base_id": reader.settings.onec_base_id, "entity": SALES,
        "organization_id": args["organization_id"], "period": args["period"], "filters": args["filters"],
        "mandatory_filters": definition["required_filters"], "group_by": groups, "joins": joins,
        "semantic_version": definition["semantic_version"], "catalog_version": snapshot["version"],
        "aggregation": f"Сумма поля {amount_field} по всем активным движениям продаж с учётом знака.",
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
    }
    if ranking:
        source["limit"] = args["limit"]
        source["order_by"] = ["value desc", "counterparty_id asc"]
        for rank, row in enumerate(rows, 1):
            row["rank"] = rank
    return BackendResult(
        data={"rows": rows, "total": format(total, ".2f") if count else None, "unit": definition["unit"]},
        sources=[source], stats=stats, warnings=warnings, complete=True,
    )
