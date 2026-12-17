"""Остаток денег организации на банковских счетах к началу учётного дня."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from tools import BackendError, BackendResult
from .balances import CENT, BalanceSlice, BalanceSliceCache, balance_amount, balance_point
from .counterparties import reference
from .models import CASH_BALANCE_METRIC_ID
from .query import BalanceQuery


async def read_cash_balance(reader, query, budget):
    """Проверить организацию и уникальность счета на всех страницах одного среза."""
    keys = ",".join(name + "_Key" for name in query.dimensions)
    amounts, pages = {}, 0
    async for page in reader.iter_pages(query, select=keys + ",СуммаBalance", order_by=keys, max_rows=budget):
        pages = page.number
        for row in page.rows:
            try:
                account = reference(row["БанковскийСчет_Key"])
                if account in amounts or reference(row["Организация_Key"]) != query.organization_id:
                    raise ValueError
                amounts[account] = balance_amount(row["СуммаBalance"])
            except (KeyError, ValueError, TypeError, InvalidOperation):
                raise BackendError("INVALID_API_RESPONSE", "Не удалось проверить счета, организацию или суммы остатков 1С.") from None
    total = sum(amounts.values(), Decimal(0)).quantize(CENT, rounding=ROUND_HALF_UP)
    return BalanceSlice(amounts, total, len(amounts), pages, datetime.now(timezone.utc).isoformat())


class CashBalanceCalculator(BalanceSliceCache):
    """Общий остаток со знаками из регистра денежных средств."""

    async def calculate(self, snapshot, request, args, definition):
        point, organization = balance_point(args, snapshot)
        query = BalanceQuery(CASH_BALANCE_METRIC_ID, point, organization)
        budget = min(request.max_rows or self.reader.settings.odata_max_rows, self.reader.settings.odata_max_rows)
        result, cached = await self.get_slice(snapshot["version"], query, budget, read_cash_balance)
        warnings = [
            "Демонстрационная методика. Учтены все банковские счета организации, включая отрицательные остатки. "
            "Валюту и сопоставимость остатков должен подтвердить заказчик.",
            "Срез на начало дня по Москве. При изменении базы страницы могут различаться.",
        ]
        value = format(result.total or Decimal(0), ".2f") if result.count else None
        rows = [{"organization_id": organization, "value": value}] if result.count else []
        if not result.count:
            warnings.append("На дату среза записей нет. Отсутствие данных не подтверждает нулевой итог.")
        source = {
            "kind": "odata", "base_id": self.reader.settings.onec_base_id, "entity": query.register, "function": "Balance",
            "organization_id": organization, "as_of": args["as_of"], "timezone": definition["timezone"],
            "dimensions": list(query.dimensions), "mandatory_filters": definition["required_filters"],
            "semantic_version": definition["semantic_version"], "catalog_version": snapshot["version"],
            "aggregation": "Сумма значений СуммаBalance по всем банковским счетам с учётом знака до момента среза.",
            "retrieved_at": result.retrieved_at, "cache_hit": cached,
        }
        stats = {"rows": result.count, "pages": result.pages, "cache_hit": int(cached)}
        return BackendResult(data={"rows": rows, "total": value, "unit": definition["unit"]},
                             sources=[source], stats=stats, warnings=warnings, complete=True)
