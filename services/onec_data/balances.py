"""Остатки по договорам покупателей и поставщиков на границу учётного дня в 1С."""

import asyncio
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from itertools import batched
from zoneinfo import ZoneInfo

from tools import BackendError, BackendResult
from .counterparties import attach_counterparties, reference
from .models import CATALOGS
from .query import BalanceQuery


KEYS = "Организация_Key,Контрагент_Key,Договор_Key"
CENT = Decimal("0.01")
MOSCOW = ZoneInfo("Europe/Moscow")


def balance_point(args, snapshot):
    """Проверить организацию и московскую границу среза до обращения к кэшу."""
    try:
        organization = reference(args["organization_id"])
        point = datetime.fromisoformat(args["as_of"])
        local = point.astimezone(MOSCOW)
        if point.utcoffset() != local.utcoffset() or local.time() != datetime.min.time():
            raise ValueError
    except (ValueError, OverflowError):
        raise BackendError("INVALID_ARGUMENTS", "Укажите начало дня по Москве и UUID организации в 1С.") from None
    if organization not in {row["id"] for row in snapshot["dimensions"]["organization"]}:
        raise BackendError("ACCESS_DENIED", "Организация недоступна.")
    return local.replace(tzinfo=None), organization


def balance_query(args, snapshot, scope):
    if args["group_by"] not in ([], ["counterparty_id"]):
        raise BackendError("INVALID_ARGUMENTS", "Для задолженности доступна только группировка по контрагентам.")
    if (args["group_by"] or args["counterparty_ids"]) and CATALOGS["counterparty"] not in scope.allowed_entity_names:
        raise BackendError("ACCESS_DENIED", "Справочник контрагентов недоступен.")
    point, organization = balance_point(args, snapshot)
    try:
        counterparties = tuple(reference(key) for key in args["counterparty_ids"])
        if len(set(counterparties)) != len(counterparties) or list(counterparties) != args["counterparty_ids"]:
            raise ValueError
    except ValueError:
        raise BackendError("INVALID_ARGUMENTS", "Укажите неповторяющиеся UUID контрагентов в 1С.") from None
    return BalanceQuery(args["metric_id"], point, organization, tuple(sorted(counterparties)))


def balance_amount(value):
    """Отклонить некорректные значения до суммирования или записи в кэш."""
    amount = Decimal(str(value))
    if not amount.is_finite() or amount.copy_abs() >= Decimal("1e28") or amount.as_tuple().exponent < -28:
        raise ValueError
    return amount


@dataclass(frozen=True)
class BalanceSlice:
    amounts: dict[str, Decimal]
    total: Decimal
    count: int
    pages: int
    retrieved_at: str


async def read_balances(reader, query, budget):
    """Проверить все договоры до выдачи или кэширования результата."""
    seen, amounts, pages = set(), {}, 0
    for keys in batched(query.counterparty_ids, 16) if query.counterparty_ids else [()]:
        batch = replace(query, counterparty_ids=keys)
        async for page in reader.iter_pages(batch, select=KEYS + ",СуммаBalance", order_by=KEYS,
                                            max_rows=budget - len(seen)):
            pages += 1
            for row in page.rows:
                try:
                    counterparty = reference(row["Контрагент_Key"])
                    identity = (counterparty, reference(row["Договор_Key"]))
                    if (identity in seen or reference(row["Организация_Key"]) != query.organization_id
                            or (keys and counterparty not in keys)):
                        raise ValueError
                    value = balance_amount(row["СуммаBalance"])
                    seen.add(identity)
                    if value > 0:
                        amounts[counterparty] = amounts.get(counterparty, Decimal(0)) + value
                except (KeyError, ValueError, TypeError, InvalidOperation):
                    raise BackendError("INVALID_API_RESPONSE", "Не удалось проверить ключи, отбор или суммы остатков 1С.") from None
    total = sum(amounts.values(), Decimal(0)).quantize(CENT, rounding=ROUND_HALF_UP)
    rounded = {key: value.quantize(CENT, rounding=ROUND_HALF_UP) for key, value in amounts.items()}
    if sum(rounded.values(), Decimal(0)) != total or any(value <= 0 for value in rounded.values()):
        raise BackendError("INVALID_API_RESPONSE", "Округление искажает положительные остатки по контрагентам.")
    return BalanceSlice(rounded, total, len(seen), pages, datetime.now(timezone.utc).isoformat())


class BalanceSliceCache:
    """Краткосрочный кэш проверенных срезов в пределах одного подключения."""

    def __init__(self, reader):
        self.reader = reader
        self.cache = {}
        self._pending = {}
        self._generation = 0

    def clear_cache(self):
        """При очистке запретить запись срезов, чтение которых уже началось."""
        self._generation += 1
        self.cache.clear()
        # После обновления можно читать новый срез, даже если старое чтение ещё не завершилось.
        for ready in self._pending.values():
            ready.set()
        self._pending.clear()

    async def get_slice(self, version, query, budget, read):
        key = (self.reader.settings.onec_base_id, version, query)
        # Ожидающие получают только сигнал завершения. Бюджет, отмена и ошибки у каждого свои.
        while ready := self._pending.get(key):
            await ready.wait()
        ttl = self.reader.settings.onec_balance_ttl_seconds
        now = time.monotonic()
        for old_key, (created, _) in list(self.cache.items()):
            if now - created >= ttl:
                del self.cache[old_key]
        if key in self.cache:
            _, result = self.cache[key]
            if result.count > budget:
                raise BackendError("ROW_LIMIT", "Остатки превышают доступный бюджет строк плана.")
            return result, True
        generation = self._generation
        if ttl:
            self._pending[key] = asyncio.Event()
        try:
            with localcontext() as precision:
                precision.prec = 64
                result = await read(self.reader, query, budget)
            if ttl and generation == self._generation:
                if len(self.cache) >= 32:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key] = (time.monotonic(), result)
            return result, False
        finally:
            if ttl and generation == self._generation:
                self._pending.pop(key).set()


class BalanceCalculator(BalanceSliceCache):
    """Положительные остатки по договорам покупателей или поставщиков."""

    async def calculate(self, snapshot, request, args, definition):
        scope = request.context
        query = balance_query(args, snapshot, scope)
        budget = min(request.max_rows or self.reader.settings.odata_max_rows, self.reader.settings.odata_max_rows)
        result, cached = await self.get_slice(snapshot["version"], query, budget, read_balances)
        amounts = result.amounts

        warnings = [
            "Демонстрационная методика. Суммируются положительные остатки по договорам без зачёта авансов. "
            "Трактовка знака, зачёт и валюта требуют подтверждения заказчиком.",
            "Срез на начало дня по Москве. При изменении базы страницы могут различаться.",
        ]
        joins, rows = [], []
        stats = {"rows": result.count, "pages": result.pages, "join_rows": 0, "join_pages": 0, "cache_hit": int(cached)}
        value = format(result.total, ".2f") if result.count else None
        if not result.count:
            warnings.append("На дату среза записей нет. Отсутствие данных не подтверждает нулевой итог.")
        elif not amounts:
            warnings.append("Остатки получены, положительных остатков по договорам нет.")
        if args["group_by"] and amounts:
            rows = [{"counterparty_id": key, "value": format(amounts[key], ".2f")} for key in sorted(amounts)]
            await attach_counterparties(self.reader, snapshot, scope, rows, budget - result.count, stats, joins, warnings)
        elif not args["group_by"] and result.count:
            rows = [{"value": value}]
        source = {
            "kind": "odata", "base_id": self.reader.settings.onec_base_id, "entity": query.register, "function": "Balance",
            "organization_id": args["organization_id"], "as_of": args["as_of"], "timezone": definition["timezone"],
            "counterparty_ids": args["counterparty_ids"], "group_by": args["group_by"], "joins": joins,
            "dimensions": list(query.dimensions), "mandatory_filters": definition["required_filters"],
            "semantic_version": definition["semantic_version"], "catalog_version": snapshot["version"],
            "aggregation": "Сумма положительных значений СуммаBalance по договорам до момента среза.",
            "retrieved_at": result.retrieved_at, "cache_hit": cached,
        }
        return BackendResult(data={"rows": rows, "total": value, "unit": definition["unit"]},
                             sources=[source], stats=stats, warnings=warnings, complete=True)
