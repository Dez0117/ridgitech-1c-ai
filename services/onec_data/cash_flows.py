"""Поступления, выбытия и чистый поток по активным движениям денежных средств."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from uuid import UUID

from tools import BackendError, BackendResult
from .models import CATALOGS, METRIC_ID, MOVEMENTS, NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID
from .query import Condition, EntityQuery, compile_query


INCOMING = "Поступление"
OUTGOING = "Выбытие"
AGGREGATIONS = {
    METRIC_ID: "Сумма активных движений вида «Поступление».",
    OUTFLOWS_METRIC_ID: "Сумма активных движений вида «Выбытие».",
    NET_FLOW_METRIC_ID: "Сумма поступлений минус сумма выбытий по активным движениям одного периода.",
}


def movement_query(snapshot, args, request, definition):
    metric = args["metric_id"]
    try:
        organization = str(UUID(args["organization_id"]))
        direction = str(UUID(args["direction_id"])) if args.get("direction_id") is not None else None
    except ValueError:
        raise BackendError("INVALID_ARGUMENTS", "Ожидались идентификаторы 1С в формате UUID.") from None
    if direction and CATALOGS["direction"] not in request.context.allowed_entity_names:
        raise BackendError("ACCESS_DENIED", "Справочник направлений недоступен.")
    for kind, key in (("organization", organization), ("direction", direction)):
        if key and key not in {row["id"] for row in snapshot["dimensions"][kind]}:
            raise BackendError("ACCESS_DENIED", "Организация или направление недоступны.")
    start = datetime.fromisoformat(args["period"]["start"])
    end = datetime.fromisoformat(args["period"]["end_exclusive"])
    if (end - start).days > 366:
        raise BackendError("INVALID_ARGUMENTS", "Период не должен превышать 366 дней.")
    required = definition["required_filters"]
    for key, value in args.get("filters", {}).items():
        if key not in required or type(value) is not type(required[key]) or value != required[key]:
            raise BackendError("INVALID_ARGUMENTS", "Фильтры метрики нельзя переопределять.")
    filters = [
        Condition(field="Period", operator="ge", value=start.isoformat()),
        Condition(field="Period", operator="lt", value=end.isoformat()),
        Condition(field="Организация_Key", value=organization),
    ]
    fields = ["Period", "Active", "Организация_Key", "ВидДвиженияДС"]
    if direction:
        filters.append(Condition(field="НаправлениеДеятельности_Key", value=direction))
        fields.append("НаправлениеДеятельности_Key")
    filters.append(Condition(field="Active", value=True))
    if metric != NET_FLOW_METRIC_ID:
        filters.append(Condition(field="ВидДвиженияДС", value=required["movement_kind"]))
    plan = EntityQuery(entity_name=MOVEMENTS, select=fields, limit=request.max_rows, sum_field=definition["amount_field"], filters=filters)
    return compile_query(plan, snapshot["schema"]), organization, direction, start, end


async def calculate_movements(reader, snapshot, request, args, definition):
    """За один проход проверить движения и накопить обе части потока с общим бюджетом строк."""
    query, organization, direction, start, end = movement_query(snapshot, args, request, definition)
    metric = args["metric_id"]
    expected_kind = definition["required_filters"].get("movement_kind")
    keys = snapshot["schema"][MOVEMENTS]["keys"]
    totals = {INCOMING: Decimal(0), OUTGOING: Decimal(0)}
    identities = set()
    pages = 0
    with localcontext() as context:
        context.prec = 50
        async for page in reader.iter_pages(query.entity_name, **query.reader_arguments()):
            pages = page.number
            for row in page.rows:
                try:
                    identity = tuple(row[key] for key in keys)
                    kind = row["ВидДвиженияДС"]
                    if (identity in identities or any(key is None or key == "" for key in identity)
                            or not start <= datetime.fromisoformat(row["Period"]) < end
                            or row["Active"] is not True or row["Организация_Key"] != organization
                            or (direction and row["НаправлениеДеятельности_Key"] != direction)
                            or kind not in totals or (expected_kind and kind != expected_kind)):
                        raise ValueError
                    amount = Decimal(str(row[definition["amount_field"]]))
                    if not amount.is_finite() or amount.copy_abs() >= Decimal("1e28"):
                        raise ValueError
                    totals[kind] += amount
                    identities.add(identity)
                except (KeyError, TypeError, ValueError, InvalidOperation):
                    raise BackendError("INVALID_API_RESPONSE", "Данные 1С не прошли проверку периода, фильтров или сумм.") from None
        # Округляем после суммирования каждой стороны, чтобы показанные слагаемые сходились с итогом.
        rounded = {kind: amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for kind, amount in totals.items()}
        result = rounded[expected_kind] if expected_kind else rounded[INCOMING] - rounded[OUTGOING]
    total = format(result, ".2f") if identities else None
    row = {"organization_id": organization, "value": total}
    if direction:
        row["direction_id"] = direction
    data = {"rows": [row] if identities else [], "total": total, "unit": definition["unit"]}
    if metric == NET_FLOW_METRIC_ID:
        data.update(inflows=format(rounded[INCOMING], ".2f") if identities else None,
                    outflows=format(rounded[OUTGOING], ".2f") if identities else None)
    source = {
        "kind": "odata", "base_id": reader.settings.onec_base_id, "entity": MOVEMENTS,
        "organization_id": organization, "direction_id": direction,
        "period": args["period"], "mandatory_filters": definition["required_filters"],
        "semantic_version": definition["semantic_version"], "catalog_version": snapshot["version"],
        "aggregation": AGGREGATIONS[metric], "retrieved_at": datetime.now(timezone.utc).isoformat(),
    }
    if direction and metric in {NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID}:
        # Имя из проверенного справочника даёт независимую опору для сверки подписей графика.
        source["direction_name"] = next(item["name"] for item in snapshot["dimensions"]["direction"]
                                        if item["id"] == direction)
    warnings = [
        "Демонстрационная методика. Состав движений, валюта и правила учёта требуют подтверждения заказчиком.",
        "Даты трактуются как даты учёта 1С в Europe/Moscow. Согласованность страниц при изменении базы не гарантируется.",
    ]
    if not identities:
        warnings.append("Выборка пуста. Отсутствие данных не подтверждает нулевой итог.")
    return BackendResult(data=data, sources=[source], warnings=warnings,
                         stats={"rows": len(identities), "pages": pages}, complete=True)
