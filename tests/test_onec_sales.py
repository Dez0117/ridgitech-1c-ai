"""Проверки оборотов и рейтинга через HTTP-адаптер и локальную публикацию OData."""

import hashlib
import json
import re
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx

from agent import AnalyticsAgent, presentation
from agent.onec_snapshot import OneCSnapshotBackend
from backend.integrations.onec_data_backend import OneCDataBackend
from scripts.check_onec import CheckIntentPlanner
from services.onec_data.client import ODataReader
from services.onec_data.config import DataSettings
from services.onec_data.main import create_app
from services.onec_data.models import (
    CATALOGS, METRIC_ID, MOVEMENTS, NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID, SALES, SALES_METRIC_ID,
)
from services.onec_data.service import OneCDataService
from tools import BackendError, create_tools


ORG, DIRECTION, SECOND_DIRECTION, A, B, C, OTHER = (str(UUID(int=n)) for n in range(1, 8))
JANUARY = {"start": "2025-01-01", "end_exclusive": "2025-02-01"}
MOVEMENT_METRICS = {METRIC_ID, OUTFLOWS_METRIC_ID, NET_FLOW_METRIC_ID}
TURNOVERS = "get_sales_turnovers"
RANKING = "get_top_counterparties"
KEYS = ["Recorder_Key", "LineNumber"]
CATALOG_FIELDS = {"Ref_Key": "Guid", "Description": "String", "DeletionMark": "Boolean"}
COMMON_FIELDS = {"Period": "DateTime", "Active": "Boolean", "Организация_Key": "Guid",
                 "НаправлениеДеятельности_Key": "Guid", "LineNumber": "Int64", "Сумма": "Double"}


def metadata(entities):
    types, sets = [], []
    for name, (keys, fields) in entities.items():
        references = "".join(f'<PropertyRef Name="{key}"/>' for key in keys)
        properties = "".join(f'<Property Name="{field}" Type="Edm.{kind}"/>' for field, kind in fields.items())
        types.append(f'<EntityType Name="{name}"><Key>{references}</Key>{properties}</EntityType>')
        sets.append(f'<EntitySet Name="{name}" EntityType="StandardODATA.{name}"/>')
    return ('<Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm">' + "".join(types)
            + '<EntityContainer>' + "".join(sets) + '</EntityContainer></Schema>').encode()


def sale(line, customer, amount, direction=DIRECTION, **changes):
    return {"Recorder_Key": str(UUID(int=100)), "LineNumber": str(line),
            "Period": "2025-01-15T12:00:00", "Active": True, "Организация_Key": ORG,
            "НаправлениеДеятельности_Key": direction, "Контрагент_Key": customer, "Сумма": amount, **changes}


class SalesFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.entities = {
            **{name: (["Ref_Key"], CATALOG_FIELDS) for name in CATALOGS.values()},
            MOVEMENTS: (["Recorder", "Recorder_Type", "LineNumber"],
                        {**COMMON_FIELDS, "Recorder": "String", "Recorder_Type": "String", "ВидДвиженияДС": "String"}),
            SALES: (KEYS, {**COMMON_FIELDS, "Recorder_Key": "Guid", "Контрагент_Key": "Guid"}),
        }
        self.catalogs = {
            CATALOGS["organization"]: {ORG: "Организация"},
            CATALOGS["direction"]: {DIRECTION: "Разработка ПО", SECOND_DIRECTION: "Обучение"},
            CATALOGS["counterparty"]: {A: "Альфа", B: "Бета", C: "Гамма"},
        }
        # Последнее движение меняет лидера с учётом правила разрешения равных сумм.
        self.sales = [
            sale(1, C, 0.10, Period="2025-01-01T00:00:00"),
            sale(2, B, "8.00", SECOND_DIRECTION),
            sale(3, C, "9.90"),
            sale(4, B, 0.30),
            sale(5, A, "7.00", SECOND_DIRECTION),
            sale(6, B, "-0.30"),
            sale(1, A, "3.00", Period="2025-01-31T23:59:59", Recorder_Key=str(UUID(int=101))),
        ]
        self.requests = []
        self.ignore_sales_filters = False
        settings = DataSettings(_env_file=None, odata_base_url="https://onec.invalid/odata",
                                odata_username="reader", odata_password="test", onec_data_token="",
                                onec_base_id="sales-test", onec_organization_ids="", odata_page_size=2,
                                odata_max_rows=100, odata_requests_per_second=50, odata_max_retries=0,
                                onec_metadata_refresh_seconds=0, onec_metadata_state_dir=None)
        self.reader = ODataReader(settings, transport=httpx.MockTransport(self.upstream))
        self.addAsyncCleanup(self.reader.close)
        self.service = OneCDataService(self.reader)
        self.app = create_app(self.service)
        await self.enterAsyncContext(self.app.router.lifespan_context(self.app))
        self.backend = OneCDataBackend("http://test.invalid", transport=httpx.ASGITransport(app=self.app))
        self.addAsyncCleanup(self.backend.close)

    def upstream(self, request):
        self.assertEqual(request.method, "GET")
        entity = request.url.path.rsplit("/", 1)[-1]
        params = request.url.params
        self.requests.append((entity, params))
        if entity == "$metadata":
            return httpx.Response(200, content=metadata(self.entities), headers={"DataServiceVersion": "3.0"})
        self.assertIn(entity, self.entities)
        predicate = params["$filter"]
        if entity == SALES:
            data = self.sales
            if self.ignore_sales_filters:
                predicate = ""
            for field, key in re.findall(r"(\w+_Key) eq guid'([^']+)'", predicate):
                data = [item for item in data if item[field] == key]
            if "Active eq true" in predicate:
                data = [item for item in data if item["Active"]]
            for operation, point in re.findall(r"Period (ge|lt) datetime'([^']+)'", predicate):
                data = [item for item in data if (item["Period"] >= point) == (operation == "ge")]
        elif entity == MOVEMENTS:
            data = []
        else:
            data = [{"Ref_Key": key, "Description": name, "DeletionMark": False}
                    for key, name in self.catalogs[entity].items()]
            identifiers = re.findall(r"Ref_Key eq guid'([^']+)'", predicate)
            if identifiers:
                data = [item for item in data if item["Ref_Key"] in identifiers]
            terms = re.findall(r"substringof\('([^']+)',Description\)", predicate)
            if terms:
                data = [item for item in data if any(s in item["Description"].lower() for s in terms)]
        skip, size = int(params["$skip"]), int(params["$top"])
        fields = params["$select"].split(",")
        return httpx.Response(200, json={"value": [{key: item[key] for key in fields} for item in data[skip:skip + size]]})

    def reads(self, entity):
        return [params for name, params in self.requests if name == entity]

    async def context(self):
        return await self.backend.context("sales", allow_demo_metrics=True)

    async def calculate(self, operation=TURNOVERS, *, context=None, **changes):
        arguments = {"metric_id": SALES_METRIC_ID, "organization_id": ORG, "period": JANUARY, **changes}
        return await self.backend.call(operation, arguments, context=context or await self.context(), timeout=10)

    async def ranking_answer(self, limit, *periods):
        requests = [{"organization_text": None, "direction_text": None, "counterparty_text": None,
                     "period_text": period, "as_of_text": None} for period in periods]
        intent = {"status": "query", "message": "", "metric_id": SALES_METRIC_ID, "operation": RANKING,
                  "group_by": [], "limit": limit, "time_grain": "none", "chart": "bar", "currency": None,
                  "requests": requests}
        question = f"Покажи топ-{limit} контрагентов по продажам за " + " и ".join(periods) + " на диаграмме."
        result = await AnalyticsAgent(CheckIntentPlanner(intent=intent), self.backend).arun(
            question, await self.context(), current_date=date(2026, 1, 1), selected_organization_id=ORG)
        self.assertEqual(result.status, "completed", result.message)
        return result


class SalesTests(SalesFixture):
    async def test_old_cash_snapshot_does_not_advertise_uncaptured_sales(self):
        xml = metadata(self.entities)
        document = {"base_id": "archive", "metadata_sha256": hashlib.sha256(xml).hexdigest(),
                    "dimensions": {"organization": [{"id": ORG, "name": "Организация"}],
                                   "direction": [{"id": DIRECTION, "name": "Разработка ПО"}]},
                    "periods": [["2025-01-01", "2025-02-01"]], "records": []}
        with TemporaryDirectory() as folder:
            (Path(folder) / "snapshot.json").write_text(json.dumps(document), encoding="utf-8")
            (Path(folder) / "metadata.xml").write_bytes(xml)
            archive = OneCSnapshotBackend(folder)
            try:
                context = await archive.context("archive", allow_demo_metrics=True)
                self.assertEqual(context.allowed_metric_ids, {METRIC_ID})
                self.assertNotIn(SALES, context.allowed_entity_names)
            finally:
                await archive.close()

    async def test_metric_discovery_preserves_receipts_and_does_not_read_sales(self):
        context = await self.context()
        self.assertEqual(self.backend.bootstrap_info["metric"]["metric_id"], METRIC_ID)
        self.assertEqual(context.allowed_metric_ids, MOVEMENT_METRICS | {SALES_METRIC_ID})
        self.assertIn(SALES, context.allowed_entity_names)
        result = await self.backend.call("search_metrics", {"query": "продажи"}, context=context, timeout=10)
        self.assertIn(SALES_METRIC_ID, {definition["metric_id"] for definition in result.data})
        restricted = replace(context, allowed_entity_names=context.allowed_entity_names - {SALES})
        result = await self.backend.call("search_metrics", {"query": "продажи"}, context=restricted, timeout=10)
        self.assertNotIn(SALES_METRIC_ID, {definition["metric_id"] for definition in result.data})
        definition = (await self.backend.call("get_metric_definition", {"metric_id": SALES_METRIC_ID},
                                              context=context, timeout=10)).data
        self.assertEqual(set(definition["supported_tools"]), {TURNOVERS, RANKING})
        self.assertEqual(definition["approval"], "demo")
        self.assertEqual(definition["required_filters"], {"active": True})
        self.assertEqual(definition["entity_name"], SALES)
        self.assertEqual(self.reads(SALES), [])
        self.assertEqual(self.reads(CATALOGS["counterparty"]), [])

    async def test_missing_sales_sources_do_not_block_receipts_or_allow_forged_scopes(self):
        for absent in (SALES, CATALOGS["counterparty"]):
            with self.subTest(absent=absent):
                original = self.entities.pop(absent)
                await self.service.snapshot(force_refresh=True)
                context = await self.context()
                self.assertEqual(context.allowed_metric_ids, MOVEMENT_METRICS)
                receipts = await self.backend.call("get_cash_receipts_by_direction", {
                    "metric_id": METRIC_ID, "organization_id": ORG, "period": JANUARY,
                    "direction_id": DIRECTION}, context=context, timeout=10)
                self.assertTrue(receipts.complete)
                forged = replace(context, allowed_metric_ids=frozenset({SALES_METRIC_ID}),
                                 allowed_entity_names=context.allowed_entity_names | {SALES, CATALOGS["counterparty"]})
                with self.assertRaises(BackendError) as caught:
                    await self.calculate(context=forged)
                self.assertEqual(caught.exception.code, "METRIC_NOT_FOUND")
                self.assertEqual(self.reads(SALES), [])
                self.entities[absent] = original

    async def test_incompatible_sales_schema_does_not_expose_sales_metric(self):
        self.entities[SALES][1]["Сумма"] = "String"
        context = await self.context()
        self.assertEqual(context.allowed_metric_ids, MOVEMENT_METRICS)

    async def test_turnovers_read_all_pages_with_organization_and_half_open_dates(self):
        self.sales.extend([
            sale(8, C, "999", Active=False),
            sale(9, A, "999", Организация_Key=OTHER),
            sale(10, B, "999", Period="2024-12-31T23:59:59"),
            sale(11, A, "999", Period="2025-02-01T00:00:00"),
        ])
        result = await self.calculate()
        self.assertTrue(result.complete)
        self.assertEqual(result.data["total"], "28.00")
        self.assertEqual(result.data["unit"], "ед. учёта")
        self.assertEqual(result.stats["rows"], 7)
        self.assertEqual([int(page["$skip"]) for page in self.reads(SALES)], [0, 2, 4, 6])
        for page in self.reads(SALES):
            self.assertEqual(set(page["$orderby"].split(",")), set(KEYS))
            self.assertTrue(set(KEYS) <= set(page["$select"].split(",")))
        self.assertEqual(self.reads(CATALOGS["counterparty"]), [])
        self.assertEqual(self.reads(MOVEMENTS), [])
        source = result.sources[0]
        self.assertEqual(source["entity"], SALES)
        self.assertEqual(source["mandatory_filters"], {"active": True})
        self.assertEqual(source["period"], JANUARY)
        self.assertEqual(source["organization_id"], ORG)

    async def test_top_aggregates_before_limiting_and_resolves_only_displayed_names(self):
        result = await self.calculate(RANKING, limit=2)
        self.assertEqual(result.stats["rows"], 7)
        self.assertEqual(result.stats["join_rows"], 2)
        self.assertEqual(result.data["total"], "28.00")
        self.assertEqual([(item["rank"], item["counterparty_id"], item["counterparty_name"], item["value"])
                          for item in result.data["rows"]], [(1, A, "Альфа", "10.00"), (2, C, "Гамма", "10.00")])
        self.assertEqual(result.sources[0]["group_by"], ["counterparty_id"])
        self.assertEqual(result.sources[0]["limit"], 2)
        for page in self.reads(CATALOGS["counterparty"]):
            self.assertIn("DeletionMark eq false", page["$filter"])
            ids = set(re.findall(r"Ref_Key eq guid'([^']+)'", page["$filter"]))
            self.assertTrue(ids and ids <= {A, C})

    async def test_top_keeps_namesakes_distinct_and_splits_large_name_queries(self):
        customers = [str(UUID(int=n)) for n in range(20, 38)]
        self.catalogs[CATALOGS["counterparty"]] = dict.fromkeys(customers, "Одно имя")
        self.sales = [sale(i, key, str(i)) for i, key in enumerate(customers, 1)]
        result = await self.calculate(RANKING, limit=17)
        expected = list(reversed(customers[1:]))
        self.assertEqual([item["counterparty_id"] for item in result.data["rows"]], expected)
        self.assertTrue(all(item["counterparty_name"] == "Одно имя" for item in result.data["rows"]))
        requested = set()
        for page in self.reads(CATALOGS["counterparty"]):
            ids = re.findall(r"Ref_Key eq guid'([^']+)'", page["$filter"])
            self.assertTrue(1 <= len(ids) <= 16)
            requested.update(ids)
        self.assertEqual(requested, set(expected))

        self.sales = [sale(i, key, "10.00") for i, key in enumerate(customers[:2], 1)]
        answer = await self.ranking_answer(2, "январь 2025")
        labels = [f"Одно имя ({key})" for key in customers[:2]]
        for rank, name in enumerate(labels, 1):
            self.assertIn(f"| {rank} | {name} | 10,00 |", answer.message)
        self.assertEqual([point["label"] for point in answer.charts[0]["points"]], labels)
        self.assertEqual([row["counterparty_name"] for row in answer.results[0]["data"]["rows"]],
                         ["Одно имя", "Одно имя"])

    async def test_namesakes_across_periods_use_uuid_only_for_distinct_customers(self):
        self.catalogs[CATALOGS["counterparty"]] = {A: "Альфа", B: "Альфа"}
        for customer, labels in ((B, [f"Альфа ({A})", f"Альфа ({B})"]), (A, ["Альфа", "Альфа"])):
            with self.subTest(customer=customer):
                self.sales = [sale(1, A, "10.00"), sale(2, customer, "10.00", Period="2025-02-15T12:00:00")]
                answer = await self.ranking_answer(1, "январь 2025", "февраль 2025")
                self.assertEqual([line for line in answer.message.splitlines() if line.startswith("| 1 |")],
                                 [f"| 1 | {name} | 10,00 |" for name in labels])
                self.assertEqual([point["label"] for point in answer.charts[0]["points"]],
                                 [labels[0] + " / 01.01.2025 - 31.01.2025", labels[1] + " / 01.02.2025 - 28.02.2025"])

    def test_namesake_filters_use_distinct_labels_without_grouping(self):
        labels = {"counterparty": {A: "Альфа", B: "Альфа"}}
        records = [{"tool": TURNOVERS, "step_id": key,
                    "arguments": {"organization_id": ORG, "period": JANUARY, "filters": {"counterparty_id": key}},
                    "data": {"rows": [{"value": "10.00"}], "total": "10.00", "unit": "ед. учёта"}} for key in (A, B)]
        message = presentation.answer({}, records, [], labels, [])
        charts, _ = presentation.charts("bar", records, labels)
        for key, point in zip((A, B), charts[0]["points"], strict=True):
            self.assertIn(f"Контрагент: Альфа ({key})", message)
            self.assertEqual(point["label"], f"Альфа ({key}) / 01.01.2025 - 31.01.2025")
        self.assertEqual(labels["counterparty"], {A: "Альфа", B: "Альфа"})

    async def test_missing_counterparty_name_does_not_remove_turnover(self):
        del self.catalogs[CATALOGS["counterparty"]][A]
        result = await self.calculate(RANKING, limit=1)
        self.assertEqual(result.data["total"], "28.00")
        first = result.data["rows"][0]
        self.assertEqual(first["counterparty_id"], A)
        self.assertIn(A, first["counterparty_name"])
        self.assertEqual(first["value"], "10.00")
        self.assertTrue(any("контрагент" in warning.casefold() for warning in result.warnings))

    async def test_turnovers_support_two_dimensions_and_keep_real_zero(self):
        result = await self.calculate(group_by=["direction_id", "counterparty_id"])
        values = {(item["direction_id"], item["counterparty_id"]): item["value"] for item in result.data["rows"]}
        self.assertEqual(values, {(DIRECTION, A): "3.00", (DIRECTION, B): "0.00", (DIRECTION, C): "10.00",
                                  (SECOND_DIRECTION, A): "7.00", (SECOND_DIRECTION, B): "8.00"})
        self.assertEqual(result.data["total"], "28.00")
        self.assertEqual(result.sources[0]["group_by"], ["direction_id", "counterparty_id"])

    async def test_filters_apply_to_sales_and_ranking(self):
        filters = {"direction_id": SECOND_DIRECTION, "counterparty_id": B}
        for operation, extra in ((TURNOVERS, {}), (RANKING, {"limit": 1})):
            with self.subTest(operation=operation):
                result = await self.calculate(operation, filters=filters, **extra)
                self.assertEqual(result.data["total"], "8.00")
                self.assertEqual(result.stats["rows"], 1)
                self.assertEqual(result.sources[0]["filters"], filters)
                predicate = self.reads(SALES)[-1]["$filter"]
                self.assertIn(f"НаправлениеДеятельности_Key eq guid'{SECOND_DIRECTION}'", predicate)
                self.assertIn(f"Контрагент_Key eq guid'{B}'", predicate)

    async def test_empty_sales_and_top_do_not_report_zero(self):
        self.sales = []
        for operation, extra in ((TURNOVERS, {}), (RANKING, {"limit": 1})):
            with self.subTest(operation=operation):
                result = await self.calculate(operation, **extra)
                self.assertIsNone(result.data["total"])
                self.assertEqual(result.data["rows"], [])
                self.assertTrue(result.complete)
                self.assertEqual(result.stats["rows"], 0)
        self.assertEqual(self.reads(CATALOGS["counterparty"]), [])

    async def test_invalid_or_duplicate_sales_across_pages_discard_the_total(self):
        self.ignore_sales_filters = True
        first = self.sales[0]
        last = self.sales[-1]
        for override in ({"Active": False}, {"Организация_Key": OTHER}, {"Period": "2025-02-01T00:00:00"},
                         {"Сумма": "NaN"}, {"Сумма": True}, {key: first[key] for key in KEYS},
                         {"Recorder_Key": first["Recorder_Key"], "LineNumber": int(first["LineNumber"])}):
            with self.subTest(override=override), self.assertRaises(BackendError) as caught:
                self.sales[-1] = {**sale(99, A, "500.00"), **override}
                await self.calculate()
            self.assertEqual(caught.exception.code, "INVALID_API_RESPONSE")
        self.sales[-1] = last
        for filters in ({"direction_id": SECOND_DIRECTION}, {"counterparty_id": A}):
            with self.subTest(filters=filters), self.assertRaises(BackendError) as caught:
                await self.calculate(filters=filters)
            self.assertEqual(caught.exception.code, "INVALID_API_RESPONSE")

    async def test_scope_and_metric_cannot_be_bypassed_by_direct_calls(self):
        context = await self.context()
        for changes, code in (
            ({"allowed_metric_ids": frozenset({METRIC_ID})}, "ACCESS_DENIED"),
            ({"allowed_organization_ids": frozenset({OTHER})}, "ACCESS_DENIED"),
            ({"allowed_entity_names": context.allowed_entity_names - {SALES}}, "ACCESS_DENIED"),
            ({"allow_demo_metrics": False}, "UNAPPROVED_METRIC"),
        ):
            with self.subTest(changes=changes), self.assertRaises(BackendError) as caught:
                await self.calculate(context=replace(context, **changes))
            self.assertEqual(caught.exception.code, code)
        with self.assertRaises(BackendError) as caught:
            await self.calculate(RANKING, limit=1, context=replace(
                context, allowed_entity_names=context.allowed_entity_names - {CATALOGS["counterparty"]}))
        self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        for changes in ({"metric_id": METRIC_ID}, {"filters": {"active": False}},
                        {"filters": {"counterparty_id": "не UUID"}}, {"filters": {"posted": True}},
                        {"group_by": ["unavailable"]}, {"group_by": ["direction_id", "direction_id"]}):
            with self.subTest(changes=changes), self.assertRaises(BackendError):
                await self.calculate(**changes)
        self.assertEqual(self.reads(SALES), [])

    async def test_top_never_returns_a_partial_ranking_on_row_overflow(self):
        context = await self.context()
        for remaining in (6, 7, 8):
            with self.subTest(remaining=remaining), self.assertRaises(BackendError) as caught:
                await self.calculate(RANKING, limit=2, context=replace(context, remaining_rows=remaining))
            self.assertEqual(caught.exception.code, "ROW_LIMIT")

    async def test_top_one_counts_all_sales_and_one_name_against_the_plan_budget(self):
        self.reader.settings.odata_max_rows = 8
        context = await self.context()
        tools = {tool.name: tool for tool in create_tools(self.backend, context)}
        definition = (await tools["get_metric_definition"].ainvoke({"metric_id": SALES_METRIC_ID}))["data"]
        common = {"metric_id": SALES_METRIC_ID, "organization_id": ORG}
        first = {**common, "period": JANUARY, "limit": 1}
        second = {**common, "period": {"start": "2025-02-01", "end_exclusive": "2025-03-01"}}
        plan = {**common, "catalog_version": definition["catalog_version"],
                "semantic_version": definition["semantic_version"], "steps": [
                    {"step_id": "top", "tool": RANKING, "arguments": first},
                    {"step_id": "sales", "tool": TURNOVERS, "arguments": second},
                ]}
        accepted = await tools["submit_query_plan"].ainvoke({"plan": plan})
        self.assertTrue(accepted["ok"], accepted)
        ranking = await tools[RANKING].ainvoke(first)
        self.assertTrue(ranking["ok"], ranking)
        self.assertEqual(len(ranking["data"]["rows"]), 1)
        self.assertEqual(ranking["stats"]["rows"], 7)
        self.assertEqual(ranking["stats"]["join_rows"], 1)
        self.assertEqual((await tools[TURNOVERS].ainvoke(second))["error"]["code"], "ROW_LIMIT")
        self.assertTrue(all("2025-01-01" in page["$filter"] for page in self.reads(SALES)))
