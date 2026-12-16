"""Локальная публикация OData для замеров пагинации, связывания и кэша 1С."""

import asyncio
from collections import Counter
import re
from uuid import UUID
from xml.etree import ElementTree as ET

import httpx

from services.onec_data.models import BALANCES, CASH_BALANCE, CATALOGS, MOVEMENTS, SALES, SUPPLIER_BALANCES


ORG = str(UUID(int=1))
DIRECTION = str(UUID(int=2))
DIRECTION_NAME = "Разработка ПО"
PARTIES = 100
TOP = 20
BALANCE_KEYS = {
    CASH_BALANCE: ("Организация", "БанковскийСчет"),
    BALANCES: ("Организация", "Контрагент", "Договор"),
    SUPPLIER_BALANCES: ("Организация", "Контрагент", "Договор"),
}


def metadata():
    """Опубликовать только поля, которые используются контрольными вопросами."""
    schema = ET.Element("Schema", xmlns="http://schemas.microsoft.com/ado/2009/11/edm", Namespace="Local")
    container = ET.SubElement(schema, "EntityContainer", Name="Local")
    catalog = {"Ref_Key": "Guid", "Description": "String", "DeletionMark": "Boolean"}
    common = {"Period": "DateTime", "Active": "Boolean", "Организация_Key": "Guid",
              "НаправлениеДеятельности_Key": "Guid", "Сумма": "Decimal",
              "Recorder_Key": "Guid", "LineNumber": "Int64"}
    fields = {**dict.fromkeys(CATALOGS.values(), catalog),
              MOVEMENTS: {**common, "ВидДвиженияДС": "String"},
              SALES: {**common, "Контрагент_Key": "Guid"},
              **dict.fromkeys(BALANCE_KEYS, {"Recorder_Key": "Guid", "LineNumber": "Int64"})}
    for name, properties in fields.items():
        entity = ET.SubElement(schema, "EntityType", Name=name)
        key = ET.SubElement(entity, "Key")
        for field in (["Ref_Key"] if "Ref_Key" in properties else ["Recorder_Key", "LineNumber"]):
            ET.SubElement(key, "PropertyRef", Name=field)
        for field, kind in properties.items():
            ET.SubElement(entity, "Property", Name=field, Type="Edm." + kind)
        ET.SubElement(container, "EntitySet", Name=name, EntityType="Local." + name)
    for name, dimensions in BALANCE_KEYS.items():
        result = ET.SubElement(schema, "ComplexType", Name=name + "_Balance")
        for field in dimensions:
            ET.SubElement(result, "Property", Name=field + "_Key", Type="Edm.Guid")
        ET.SubElement(result, "Property", Name="СуммаBalance", Type="Edm.Decimal")
        fn = ET.SubElement(container, "FunctionImport", Name="Balance", IsBindable="true", IsSideEffecting="false",
                           ReturnType=f"Collection(Local.{name}_Balance)")
        for parameter, kind in {"bindingParameter": "Local." + name, "Period": "Edm.DateTime",
                                "Condition": "Edm.String", "Dimensions": "Edm.String"}.items():
            ET.SubElement(fn, "Parameter", Name=parameter, Type=kind)
    return ET.tostring(schema, encoding="utf-8")


def party(index):
    return str(UUID(int=1000 + index))


def catalog_row(key, name):
    return {"Ref_Key": key, "Description": name, "DeletionMark": False}


def generate(entity, index):
    key = str(UUID(int=index + 1))
    row = {"Организация_Key": ORG}
    if entity == CASH_BALANCE:
        return {**row, "БанковскийСчет_Key": key, "СуммаBalance": -1 if index % 2 else 6}
    if entity in (BALANCES, SUPPLIER_BALANCES):
        positive = 5 if entity == BALANCES else 8
        return {**row, "Контрагент_Key": party(index % PARTIES), "Договор_Key": key,
                "СуммаBalance": -2 if index % 2 else positive}
    row.update(Period="2025-01-15T10:00:00", Active=True, НаправлениеДеятельности_Key=DIRECTION,
               Recorder_Key=key, LineNumber=1)
    if entity == SALES:
        return {**row, "Контрагент_Key": party(index % PARTIES), "Сумма": index % PARTIES + 1}
    outgoing = index % 2
    return {**row, "ВидДвиженияДС": "Выбытие" if outgoing else "Поступление", "Сумма": "2.00" if outgoing else "5.25"}


class LocalOData:
    """Отвечает в памяти и считает все обращения, включая загрузку схемы и справочников."""

    def __init__(self, rows, latency_ms):
        self.latency = latency_ms / 1000
        self.xml = metadata()
        self.requests = Counter()
        self.body_bytes = 0
        self.parties = {party(i): catalog_row(party(i), f"Контрагент {i}") for i in range(PARTIES)}
        self.rows = {entity: [generate(entity, index) for index in range(rows)]
                     for entity in (MOVEMENTS, SALES, *BALANCE_KEYS)}
        for register, dimensions in BALANCE_KEYS.items():
            self.rows[register].sort(key=lambda row: tuple(row[d + "_Key"] for d in dimensions))
        self.rows[CATALOGS["organization"]] = [catalog_row(ORG, "Организация")]
        self.rows[CATALOGS["direction"]] = [catalog_row(DIRECTION, DIRECTION_NAME)]

    async def __call__(self, request):
        if request.method != "GET" or request.url.host != "load.invalid":
            raise ValueError("Разрешены только локальные запросы GET.")
        await asyncio.sleep(self.latency)
        path = request.url.path.removeprefix("/odata/")
        entity = path.split("/", 1)[0]
        self.requests[entity] += 1
        if entity == "$metadata":
            response = httpx.Response(200, content=self.xml, headers={"DataServiceVersion": "3.0"})
        else:
            params = request.url.params
            predicate = params.get("$filter", "")
            if entity == CATALOGS["counterparty"]:
                keys = re.findall(r"Ref_Key eq guid'([^']+)'", predicate)
                if not 1 <= len(keys) <= 16:
                    raise ValueError("Ожидается пакет идентификаторов контрагентов.")
                rows = [self.parties[key] for key in sorted(keys)]
            else:
                rows = self.rows[entity]
            if entity in BALANCE_KEYS and ("/Balance(" not in path or ORG not in path or "2025-02-01" not in path):
                raise ValueError("Неверный срез остатков.")
            if entity in (MOVEMENTS, SALES):
                if not all(token in predicate for token in (ORG, "Active eq true", "2025-01-01", "2025-02-01")):
                    raise ValueError("Нет обязательного отбора по движениям.")
                movement = re.search(r"ВидДвиженияДС eq '([^']+)'", predicate)
                if movement:
                    rows = [row for row in rows if row["ВидДвиженияДС"] == movement[1]]
            skip, top = int(params["$skip"]), int(params["$top"])
            fields = params["$select"].split(",")
            response = httpx.Response(200, json={"value": [
                {field: row[field] for field in fields} for row in rows[skip:skip + top]
            ]})
        self.body_bytes += len(response.content)
        return response
