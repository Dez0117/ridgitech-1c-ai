import asyncio
from contextlib import aclosing
import json
import time
from datetime import datetime, timezone
from uuid import UUID, uuid4

from pydantic import ValidationError

from tools import BackendError, BackendResult
from tools import (get_cash_balance, get_cash_receipts_by_direction, get_entity_schema, get_metric_definition,
                   get_sales_turnovers, get_top_counterparties, resolve_dimension, search_metrics)
from tools._models import BalanceArguments, CashFlowArguments
from .balances import BalanceCalculator
from .cash_balance import CashBalanceCalculator
from .cash_flows import calculate_movements
from .client import ODataReader, dimension_row
from .models import (BALANCE_METRICS, BALANCE_REGISTERS, CASH_BALANCE, CASH_BALANCE_METRIC_ID,
                     CATALOGS, METRIC_ID, MOVEMENTS, NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID, SALES, SALES_METRIC_ID)
from .observability import current_trace, log_event, request_scope
from .metadata_state import MetadataState, schema_diff
from .query import Condition, EntityQuery, Ordering, compile_query
from .sales import calculate_sales


ARGUMENTS = {
    "search_metrics": search_metrics.Arguments,
    "get_metric_definition": get_metric_definition.Arguments,
    "get_entity_schema": get_entity_schema.Arguments,
    "resolve_dimension": resolve_dimension.Arguments,
    "get_cash_receipts_by_direction": get_cash_receipts_by_direction.Arguments,
    "get_cash_outflows": CashFlowArguments,
    "get_net_cash_flow": CashFlowArguments,
    "get_cash_balance": get_cash_balance.Arguments,
    "get_sales_turnovers": get_sales_turnovers.Arguments,
    "get_top_counterparties": get_top_counterparties.Arguments,
    **dict.fromkeys(BALANCE_METRICS, BalanceArguments),
}


def normalized(value):
    return value.casefold().replace("ё", "е").strip()


class OneCDataService:
    """Каталог и расчёты по разрешённым регистрам 1С."""

    def __init__(self, reader: ODataReader, *, enable_sales=True, enable_balances=True, enable_flows=True):
        self.reader = reader
        self.enable_flows = enable_flows
        self.enable_sales = enable_sales
        self.enable_balances = enable_balances
        self.balances = BalanceCalculator(reader)
        self.cash_balance = CashBalanceCalculator(reader)
        self.settings = reader.settings
        self.catalog = reader.load_catalog()
        self.catalog_lock = asyncio.Lock()
        self.cached = None
        self.cached_at = 0.0
        self.metadata_lock = asyncio.Lock()
        self.cached_metadata = None
        self.metadata_cached_at = 0.0
        self.metadata_error = None
        self.metadata_state = MetadataState(self.settings)
        self.observed_metadata = self.metadata_state.load()

    async def metadata(self, *, force_refresh=False):
        async with self.metadata_lock:
            if not force_refresh and self.metadata_error is None and self.cached_metadata is not None and time.monotonic() - self.metadata_cached_at < self.settings.onec_metadata_ttl_seconds:
                return self.cached_metadata
            discovered, version = await self.reader.discover_metadata()
            exposed = self.reader.published_catalog(
                discovered, enable_sales=self.enable_sales, enable_balances=self.enable_balances,
                sales_amount=self.catalog.entities[SALES].amount_field,
            )
            if force_refresh:
                self.balances.clear_cache()
                self.cash_balance.clear_cache()
            validation_error = None
            try:
                self.reader.validate_metadata(exposed, movement_amount=self.catalog.entities[MOVEMENTS].amount_field)
            except BackendError as exc:
                validation_error = exc
            accepted = validation_error is None
            previous = self.observed_metadata
            if previous is None or previous["version"] != version or previous["accepted"] != accepted:
                event = {"timestamp": datetime.now(timezone.utc).isoformat(),
                         "event": "metadata_changed" if previous else "metadata_initialized",
                         "previous_version": previous["version"] if previous else None, "catalog_version": version,
                         "accepted": accepted, "diff": schema_diff(previous["schema"], discovered) if previous else None}
                try:
                    self.metadata_state.record(discovered, version, accepted, event)
                except BackendError as exc:
                    self.metadata_error = exc
                    raise
                self.observed_metadata = {"schema": discovered, "version": version, "accepted": accepted}
                log_event(event["event"], **{key: value for key, value in event.items() if key not in {"event", "timestamp"}})
            self.metadata_error = validation_error
            if validation_error:
                log_event("metadata_rejected", catalog_version=version, error_code=validation_error.code)
                raise validation_error
            result = exposed, version
            self.cached_metadata, self.metadata_cached_at = result, time.monotonic()
            log_event("metadata_refreshed", catalog_version=result[1])
            return result

    async def refresh_metadata_loop(self, *, collector=None):
        while True:
            interval = self.settings.onec_metadata_refresh_seconds
            if interval <= 0:
                return
            await asyncio.sleep(interval)
            with request_scope("metadata-refresh-" + uuid4().hex, 60, collector=collector):
                try:
                    async with asyncio.timeout(60):
                        await self.snapshot(force_refresh=True)
                except BackendError as exc:
                    log_event("metadata_refresh_failed", error_code=exc.code, **exc.details)
                except TimeoutError:
                    log_event("metadata_refresh_failed", error_code="TIMEOUT", stage="deadline")
                except Exception as exc:
                    log_event("metadata_refresh_failed", error_type=type(exc).__name__)

    async def snapshot(self, *, force_refresh=False):
        schema, schema_version = await self.metadata(force_refresh=force_refresh)
        # План устаревает при изменении схемы 1С или настроек расчёта.
        version = f"{schema_version}.{self.catalog.digest}"
        async with self.catalog_lock:
            if not force_refresh and self.cached is not None and self.cached["version"] == version and time.monotonic() - self.cached_at < self.settings.onec_catalog_ttl_seconds:
                return self.cached
            dimensions = {}
            for kind in ("organization", "direction"):
                dimensions[kind] = await self.load_dimension(kind, schema)
            allowed = {str(UUID(key.strip())) for key in self.settings.onec_organization_ids.split(",") if key.strip()}
            if allowed:
                dimensions["organization"] = [row for row in dimensions["organization"] if row["id"] in allowed]
            self.cached = {"schema": schema, "version": version, "dimensions": dimensions}
            self.cached_at = time.monotonic()
            return self.cached

    async def load_dimension(self, kind, schema):
        query = compile_query(EntityQuery(entity_name=CATALOGS[kind], select=["Ref_Key", "Description", "DeletionMark"],
                              filters=[Condition(field="DeletionMark", value=False)], order_by=[Ordering(field="Ref_Key")]), schema)
        rows, _ = await self.reader.rows(query.entity_name, **query.reader_arguments())
        return [dimension_row(row) for row in rows]

    async def search_counterparties(self, query, snapshot, scope):
        target = normalized(query)
        filters = [Condition(field="DeletionMark", value=False)]
        alternatives = []
        try:
            condition = Condition(field="Ref_Key", value=str(UUID(query)))
            filters.append(condition)
        except ValueError:
            condition = None
            # Фильтр даёт надмножество совпадений е/ё без неподдерживаемых вложенных функций 1С.
            chunks = [part for part in target.split("е") if part]
            if chunks:
                filters.append(Condition(field="Description", operator="contains", value=max(chunks, key=len)))
            else:
                alternatives = [Condition(field="Description", operator="contains", value=letter) for letter in ("е", "ё")]
        limit = min(self.settings.onec_dimension_search_limit, self.settings.odata_max_rows)
        plan = EntityQuery(entity_name=CATALOGS["counterparty"], select=["Ref_Key", "Description", "DeletionMark"],
                           filters=filters, any_of=alternatives, limit=self.settings.odata_max_rows)
        compiled = compile_query(plan, snapshot["schema"], allowed_entities=frozenset(scope.allowed_entity_names))
        candidates, truncated, pages, seen, scanned = [], False, 0, set(), 0
        async with aclosing(self.reader.iter_pages(compiled.entity_name, **compiled.reader_arguments(), truncate=True, page_size=limit + 1)) as source:
            async for page in source:
                pages, scanned = page.number, scanned + len(page.rows)
                for row in page.rows:
                    candidate = dimension_row(row)
                    if candidate["id"] in seen:
                        raise BackendError("INVALID_API_RESPONSE", "Ответ справочника содержит повторяющиеся идентификаторы.")
                    seen.add(candidate["id"])
                    matches = candidate["id"] == condition.value if condition else target in normalized(candidate["name"])
                    if condition and not matches:
                        raise BackendError("INVALID_API_RESPONSE", "Ответ справочника не соответствует UUID поиска.")
                    if matches:
                        candidates.append(candidate)
                    if len(candidates) > limit:
                        truncated = True
                        break
                truncated = truncated or page.truncated
                if truncated:
                    break
        candidates = candidates[:limit]
        warnings = ["Поиск неполный: уточните название или UUID контрагента; показанный кандидат может быть не единственным."] if truncated else []
        return BackendResult(data=candidates, warnings=warnings,
                             stats={"rows": len(candidates), "pages": pages, "scanned_rows": scanned, "truncated": int(truncated)}, complete=not truncated)

    def definitions(self, snapshot, scope=None, *, only=None):
        allowed = set(snapshot["schema"])
        if scope:
            allowed.intersection_update(scope.allowed_entity_names)
        metrics = {}
        for key, metric in self.catalog.metrics.items():
            if (only is not None and key != only) or (scope and key not in scope.allowed_metric_ids):
                continue
            if metric.approval == "draft" or metric.entity_name not in allowed:
                continue
            if not self.enable_flows and key in {OUTFLOWS_METRIC_ID, NET_FLOW_METRIC_ID}:
                continue
            metrics[key] = self.catalog.definition(key, snapshot["version"], self.settings.odata_max_rows, allowed)
        return metrics

    async def bootstrap(self):
        snapshot = await self.snapshot()
        metrics = self.definitions(snapshot)
        if not metrics:
            raise BackendError("UNAPPROVED_METRIC", "Для опубликованных источников нет доступных методик.")
        return {
            "base_id": self.settings.onec_base_id,
            "allowed_metric_ids": list(metrics),
            "allowed_entity_names": sorted(snapshot["schema"]),
            "organizations": snapshot["dimensions"]["organization"],
            "directions": snapshot["dimensions"]["direction"],
            "catalog_version": snapshot["version"],
            "metric": metrics.get(METRIC_ID, next(iter(metrics.values()))),
        }

    async def call(self, request):
        result = await self._call(request)
        trace = current_trace.get()
        if trace:
            result.stats.update(trace.metrics)
            result.stats["duration_ms"] = round((time.monotonic() - trace.started) * 1000, 3)
        return result

    async def _call(self, request):
        if request.context.base_id != self.settings.onec_base_id:
            raise BackendError("ACCESS_DENIED", "База недоступна в текущем контексте.")
        try:
            args = ARGUMENTS[request.operation].model_validate_json(json.dumps(request.arguments)).model_dump(mode="json")
        except ValidationError:
            raise BackendError("INVALID_ARGUMENTS", "Проверьте аргументы операции.") from None
        scope = request.context
        for key, allowed in (("metric_id", scope.allowed_metric_ids), ("organization_id", scope.allowed_organization_ids), ("entity_name", scope.allowed_entity_names)):
            if key in args and args[key] not in allowed:
                raise BackendError("ACCESS_DENIED", "Параметр недоступен в текущем контексте.")
        snapshot = await self.snapshot()
        if request.expected_catalog_version is not None and request.expected_catalog_version != snapshot["version"]:
            raise BackendError("STALE_PLAN", "Каталог изменился. Обновите определение метрики и план.")
        operation = request.operation
        if "metric_id" in args:
            metric = self.catalog.metrics.get(args["metric_id"])
            if metric and metric.approval == "draft":
                raise BackendError("UNAPPROVED_METRIC", "Методика ещё не согласована.")
            if metric and metric.entity_name not in scope.allowed_entity_names:
                raise BackendError("ACCESS_DENIED", "Регистр недоступен.")
            definition = self.definitions(snapshot, scope, only=args["metric_id"]).get(args["metric_id"])
            if definition is None:
                raise BackendError("METRIC_NOT_FOUND", "Метрика не поддерживается сервисом 1С.")
        if operation == "search_metrics":
            matches, warnings = self.catalog.search(args["query"])
            found = [metric for key, metric in self.definitions(snapshot, scope).items() if key in matches]
            return BackendResult(data=found, warnings=warnings, complete=True)
        if operation == "get_metric_definition":
            return BackendResult(data=definition, complete=True)
        if operation == "get_entity_schema":
            entity = args["entity_name"]
            if entity not in snapshot["schema"]:
                raise BackendError("ACCESS_DENIED", "Источник не опубликован для этого сценария.")
            query_type = BalanceArguments if entity in BALANCE_REGISTERS.values() else EntityQuery
            if entity == CASH_BALANCE:
                query_type = get_cash_balance.Arguments
            # Связи из XML могут вести за пределы области доступа. Публикуем только проверенные связи TOML.
            schema = snapshot["schema"][entity]
            allowed = set(snapshot["schema"]).intersection(scope.allowed_entity_names)
            return BackendResult(data={"entity_name": entity, **schema, "navigation": {}, "expand_paths": [],
                **self.catalog.entity_info(entity, allowed),
                "catalog_version": snapshot["version"], "query_plan_schema": query_type.model_json_schema(),
                "query_execution": "Структурированный план проверяется слоем данных; расчёты доступны через согласованные инструменты метрик."}, complete=True)
        if operation == "resolve_dimension":
            if CATALOGS[args["dimension"]] not in scope.allowed_entity_names:
                raise BackendError("ACCESS_DENIED", "Справочник недоступен.")
            query = args["query"].strip()
            if not query:
                raise BackendError("INVALID_ARGUMENTS", "Укажите название или UUID для поиска.")
            if args["dimension"] == "counterparty":
                return await self.search_counterparties(query, snapshot, scope)
            else:
                candidates = snapshot["dimensions"][args["dimension"]]
            if args["dimension"] == "organization":
                candidates = [row for row in candidates if row["id"] in scope.allowed_organization_ids]
            query = normalized(query)
            return BackendResult(data=[row for row in candidates if query in normalized(row["name"]) or query == row["id"]], complete=True)
        if operation not in definition["supported_tools"]:
            raise BackendError("INVALID_ARGUMENTS", "Операция не соответствует выбранной метрике.")
        if definition["approval"] != "approved" and not (definition["approval"] == "demo" and scope.allow_demo_metrics):
            raise BackendError("UNAPPROVED_METRIC", "Для этой методики требуется явный демонстрационный режим.")
        if args["metric_id"] == SALES_METRIC_ID:
            result = await calculate_sales(self.reader, snapshot, request, args, definition)
        elif args["metric_id"] in BALANCE_REGISTERS:
            result = await self.balances.calculate(snapshot, request, args, definition)
        elif args["metric_id"] == CASH_BALANCE_METRIC_ID:
            result = await self.cash_balance.calculate(snapshot, request, args, definition)
        else:
            result = await calculate_movements(self.reader, snapshot, request, args, definition)
        for source in result.sources:
            source.update(amount_field=definition["amount_field"], catalog_revision=self.catalog.revision,
                          semantic_digest=self.catalog.digest)
        return result
