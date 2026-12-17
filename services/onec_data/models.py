from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from tools._models import BackendResult


METRIC_ID = "cash_receipts_by_direction"
OUTFLOWS_METRIC_ID = "cash_outflows"
NET_FLOW_METRIC_ID = "net_cash_flow"
CASH_BALANCE_METRIC_ID = "cash_balance"
CASH_BALANCE = "AccumulationRegister_ДенежныеСредства"
MOVEMENTS = "AccumulationRegister_ДвиженияДенежныхСредств_RecordType"
SALES_METRIC_ID = "sales_turnovers"
SALES = "AccumulationRegister_Продажи_RecordType"
BALANCES_METRIC_ID = "customer_balances"
BALANCES = "AccumulationRegister_РасчетыСПокупателями"
SUPPLIER_BALANCES_METRIC_ID = "supplier_balances"
SUPPLIER_BALANCES = "AccumulationRegister_РасчетыСПоставщиками"
BALANCE_METRICS = {
    "get_customer_balances": BALANCES_METRIC_ID,
    "get_supplier_balances": SUPPLIER_BALANCES_METRIC_ID,
}
BALANCE_REGISTERS = {BALANCES_METRIC_ID: BALANCES, SUPPLIER_BALANCES_METRIC_ID: SUPPLIER_BALANCES}
CATALOGS = {
    "organization": "Catalog_Организации",
    "direction": "Catalog_НаправленияДеятельности",
    "counterparty": "Catalog_Контрагенты",
}
ENTITIES = frozenset({MOVEMENTS, SALES, *CATALOGS.values()})
Operation = Literal["search_metrics", "get_metric_definition", "get_entity_schema", "resolve_dimension",
                    "get_cash_outflows", "get_net_cash_flow", "get_cash_balance",
                    "get_cash_receipts_by_direction", "get_sales_turnovers", "get_top_counterparties",
                    "get_customer_balances", "get_supplier_balances"]


class RequestScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(min_length=1, max_length=200)
    base_id: str = Field(min_length=1, max_length=100)
    allowed_metric_ids: list[str] = Field(max_length=100)
    allowed_organization_ids: list[str] = Field(max_length=1000)
    allowed_entity_names: list[str] = Field(max_length=100)
    allow_demo_metrics: bool = False


class DataCall(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation: Operation
    arguments: dict[str, Any]
    context: RequestScope
    timeout: float = Field(gt=0, le=60)
    max_rows: int | None = Field(default=None, ge=1, le=100000)
    expected_catalog_version: str | None = Field(default=None, min_length=1, max_length=200)


__all__ = ["BackendResult", "DataCall", "RequestScope"]
