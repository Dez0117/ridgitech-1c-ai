"""Справочник контрагентов для пакетного связывания результатов 1С."""

from itertools import batched
from uuid import UUID

from tools import BackendError
from .client import dimension_row
from .models import CATALOGS
from .query import Condition, EntityQuery, compile_query


EMPTY_REF = str(UUID(int=0))


def reference(value):
    if not isinstance(value, str):
        raise ValueError
    return str(UUID(value))


async def counterparty_names(reader, snapshot, scope, identifiers, remaining):
    """Получить только нужные имена пакетами в пределах оставшегося бюджета плана."""
    names = {}
    pages = 0
    for keys in batched(sorted(identifiers - {EMPTY_REF}), 16):
        if remaining <= 0:
            raise BackendError("ROW_LIMIT", "Для имён контрагентов не хватает бюджета строк плана.")
        plan = EntityQuery(
            entity_name=CATALOGS["counterparty"], select=["Ref_Key", "Description", "DeletionMark"],
            filters=[Condition(field="DeletionMark", value=False)],
            any_of=[Condition(field="Ref_Key", value=key) for key in keys], limit=min(len(keys), remaining),
        )
        query = compile_query(plan, snapshot["schema"], allowed_entities=frozenset(scope.allowed_entity_names))
        rows, count = await reader.rows(query.entity_name, **query.reader_arguments())
        pages += count
        remaining -= len(rows)
        for row in rows:
            candidate = dimension_row(row)
            key = candidate["id"]
            if key not in keys or key in names:
                raise BackendError("INVALID_API_RESPONSE", "Справочник вернул повторный или посторонний UUID контрагента.")
            names[key] = candidate["name"]
    return names, pages


async def attach_counterparties(reader, snapshot, scope, rows, remaining, stats, joins, warnings):
    """Дополнить только выводимые группы и сохранить сведения об источнике имён."""
    customers, join_pages = await counterparty_names(
        reader, snapshot, scope, {row["counterparty_id"] for row in rows}, remaining)
    stats.update(join_rows=len(customers), join_pages=join_pages)
    joins.append({"entity": CATALOGS["counterparty"], "from": "Контрагент_Key", "to": "Ref_Key",
                  "rows": len(customers), "pages": join_pages, "method": "client_side_join"})
    for row in rows:
        key = row["counterparty_id"]
        row["counterparty_name"] = customers.get(key, "Без контрагента" if key == EMPTY_REF else f"Контрагент {key}")
    if any(row["counterparty_id"] not in customers for row in rows):
        warnings.append("Для части строк имя контрагента недоступно. Строки сохранены в расчёте.")
