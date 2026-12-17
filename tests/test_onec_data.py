from dataclasses import replace
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
from tempfile import TemporaryDirectory
import asyncio
import json
import io
import re
import time
import unittest
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from backend.integrations.onec_data_backend import OneCDataBackend
from services.onec_data.client import ODataReader
from services.onec_data.config import DataSettings
from services.onec_data.main import create_app
from services.onec_data.models import CATALOGS, ENTITIES, METRIC_ID, MOVEMENTS
from services.onec_data.semantics import DEFAULT_CATALOG
from services.onec_data.service import OneCDataService
from scripts import check_onec
from tools import BackendError, ToolContext, create_tools


ORG = "00000000-0000-0000-0000-000000000001"
DIRECTION = "00000000-0000-0000-0000-000000000002"
OTHER = "00000000-0000-0000-0000-000000000003"
XML_FIELDS = {"Ref_Key": "Edm.Guid", "Description": "Edm.String", "DeletionMark": "Edm.Boolean"}
MOVEMENT_FIELDS = {"Recorder": "Edm.String", "Recorder_Type": "Edm.String", "LineNumber": "Edm.Int64", "Period": "Edm.DateTime", "Active": "Edm.Boolean", "Организация_Key": "Edm.Guid", "НаправлениеДеятельности_Key": "Edm.Guid", "ВидДвиженияДС": "Edm.String", "Сумма": "Edm.Double"}


def metadata_xml(entities=ENTITIES):
    types, sets = [], []
    for entity in sorted(entities):
        fields = MOVEMENT_FIELDS if entity == MOVEMENTS else XML_FIELDS
        keys = ["Recorder", "Recorder_Type", "LineNumber"] if entity == MOVEMENTS else ["Ref_Key"]
        types.append(f'<EntityType Name="{entity}"><Key>' + "".join(f'<PropertyRef Name="{key}"/>' for key in keys) + '</Key>' + "".join(f'<Property Name="{name}" Type="{kind}"/>' for name, kind in fields.items()) + '</EntityType>')
        sets.append(f'<EntitySet Name="{entity}" EntityType="StandardODATA.{entity}"/>')
    return ('<Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm">' + "".join(types) + '<EntityContainer>' + "".join(sets) + '</EntityContainer></Schema>').encode()


def row(line=1, amount="0.10", **changes):
    return {"Recorder": OTHER, "Recorder_Type": "StandardODATA.Document_ПоступлениеНаРасчетныйСчет", "LineNumber": line, "Period": "2025-01-15T12:00:00", "Active": True, "Организация_Key": ORG, "НаправлениеДеятельности_Key": DIRECTION, "ВидДвиженияДС": "Поступление", "Сумма": amount, **changes}


class OneCDataTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.rows = [row(1, "0.10"), row(2, "0.20")]
        self.rows_by_period = {}
        self.directions = [{"Ref_Key": DIRECTION, "Description": "Разработка ПО"}]
        self.counterparties = [{"Ref_Key": OTHER, "Description": "Контрагент"}]
        self.metadata_entities = ENTITIES
        self.requests = []
        self.movement_reads = 0
        self.fail_movement_on = None
        self.movement_failure = "ODATA_AUTH"
        settings = DataSettings(odata_base_url="https://onec.invalid/odata", odata_username="reader", odata_password=SecretStr("test-password"), odata_page_size=1, odata_requests_per_second=50,
                                onec_metadata_refresh_seconds=0, onec_metadata_state_dir=None)
        self.reader = ODataReader(settings, transport=httpx.MockTransport(self.upstream))
        self.service = OneCDataService(self.reader)
        self.app = create_app(self.service)
        self.lifespan = self.app.router.lifespan_context(self.app)
        await self.lifespan.__aenter__()
        self.backend = OneCDataBackend("http://data.invalid", transport=httpx.ASGITransport(app=self.app))
        self.context = ToolContext("test", "itmo", frozenset({METRIC_ID}), frozenset({ORG}), ENTITIES, allow_demo_metrics=True)
        self.args = {"metric_id": METRIC_ID, "organization_id": ORG, "direction_id": DIRECTION, "period": {"start": "2025-01-01", "end_exclusive": "2025-02-01"}, "filters": {}}

    def upstream(self, request):
        self.requests.append(request)
        self.assertEqual(request.method, "GET")
        if request.url.path.endswith("$metadata"):
            return httpx.Response(200, content=metadata_xml(self.metadata_entities), headers={"DataServiceVersion": "3.0"})
        if request.url.path.endswith(MOVEMENTS):
            self.movement_reads += 1
            if self.movement_reads == self.fail_movement_on:
                if self.movement_failure == "TIMEOUT":
                    raise httpx.ReadTimeout("Тестовый тайм-аут.", request=request)
                return httpx.Response(401)
            self.assertNotIn(b"+", request.url.query)
            predicate = request.url.params["$filter"]
            self.assertIn("Period lt datetime'", predicate)
            self.assertIn("Active eq true", predicate)
            start = predicate.split("Period ge datetime'", 1)[1][:10]
            data = self.rows_by_period.get(start, self.rows)
        else:
            entity = request.url.path.split("/")[-1]
            data = {
                CATALOGS["organization"]: [{"Ref_Key": ORG, "Description": "Организация"}],
                CATALOGS["direction"]: self.directions,
                CATALOGS["counterparty"]: self.counterparties,
            }[entity]
            if entity == CATALOGS["counterparty"]:
                predicate = request.url.params["$filter"]
                found = re.findall(r"substringof\('((?:[^']|'')*)',Description\)", predicate)
                if found:
                    queries = [query.replace("''", "'") for query in found]
                    data = [item for item in data if any(query in item["Description"].lower() for query in queries)]
                identifier = re.search(r"Ref_Key eq guid'([^']+)'", predicate)
                if identifier:
                    data = [item for item in data if item["Ref_Key"] == identifier.group(1)]
            data = [{"DeletionMark": False, **item} for item in data]
        skip = int(request.url.params["$skip"])
        top = int(request.url.params["$top"])
        return httpx.Response(200, json={"value": data[skip:skip + top]})

    async def asyncTearDown(self):
        await self.backend.close()
        await self.lifespan.__aexit__(None, None, None)
        await self.reader.close()

    async def invoke(self, args=None, context=None):
        return await self.backend.call("get_cash_receipts_by_direction", args or self.args, context=context or self.context, timeout=30)

    async def accepted_two_period_plan(self):
        info = await self.backend.bootstrap()
        second = {**self.args, "period": {"start": "2025-02-01", "end_exclusive": "2025-03-01"}}
        plan = {
            "metric_id": METRIC_ID, "organization_id": ORG,
            "semantic_version": info.metric["semantic_version"], "catalog_version": info.catalog_version,
            "steps": [
                {"step_id": "first", "tool": "get_cash_receipts_by_direction", "arguments": self.args},
                {"step_id": "second", "tool": "get_cash_receipts_by_direction", "arguments": second},
            ],
        }
        tools = {tool.name: tool for tool in create_tools(self.backend, self.context)}
        accepted = await tools["submit_query_plan"].ainvoke({"plan": plan})
        self.assertTrue(accepted["ok"], accepted)
        return tools["get_cash_receipts_by_direction"], second

    async def test_changed_catalog_rejects_accepted_plan_before_reading_movements(self):
        tool, _ = await self.accepted_two_period_plan()
        self.metadata_entities = ENTITIES | {"Catalog_Дополнительный"}
        await self.service.snapshot(force_refresh=True)
        result = await tool.ainvoke(self.args)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"]["code"], "STALE_PLAN")
        self.assertEqual(self.movement_reads, 0)

    async def test_http_adapter_paginates_and_returns_exact_decimal(self):
        result = await self.invoke()
        self.assertEqual(result.data["total"], "0.30")
        self.assertTrue(result.complete)
        self.assertEqual(result.stats["rows"], 2)
        self.assertEqual(result.stats["pages"], 3)
        self.assertEqual(result.sources[0]["entity"], MOVEMENTS)
        self.assertNotEqual(result.data["unit"], "RUB")

    async def check_script(self, *arguments):
        self.reader.settings.odata_page_size = 100
        app, clients = self.app, []

        class LocalBackend(OneCDataBackend):
            def __init__(self, url, token=""):
                super().__init__(url, token, transport=httpx.ASGITransport(app=app))
                clients.append(self)

        args = check_onec.create_parser().parse_args(["--allow-demo", "--organization", ORG, *arguments])
        try:
            with (patch.dict("os.environ", {"ONEC_DATA_TOKEN": ""}),
                  patch.object(check_onec, "OneCDataBackend", LocalBackend),
                  patch("backend.integrations.agent_service.OneCDataBackend", LocalBackend)):
                return await check_onec.check(args)
        finally:
            self.assertTrue(all(client.http.is_closed for client in clients))

    async def test_check_script_defaults_to_structured_and_preserves_basic_report(self):
        report = await self.check_script()
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["planner_mode"], "structured")
        self.assertEqual(report["total_across_checked_organizations"], "0.30")
        result = report["results"][0]
        self.assertEqual(result["verification"]["status"], "passed")
        self.assertEqual(result["backend_integration_status"], "completed")
        self.assertEqual(result["data"]["total"], "0.30")
        self.assertEqual(result["charts"], [])
        self.assertEqual(self.movement_reads, 3)

    async def test_check_script_verifies_comparison_and_line_chart(self):
        self.rows_by_period["2025-02-01"] = [row(3, "0.60", Period="2025-02-15T12:00:00")]
        report = await self.check_script("--compare-start", "2025-02-01", "--compare-end-exclusive", "2025-03-01", "--chart", "line")
        result = report["results"][0]
        self.assertEqual([read["data"]["total"] for read in result["period_results"]], ["0.30", "0.60"])
        self.assertEqual(result["comparisons"][0]["delta"], "-0.30")
        self.assertEqual(result["comparisons"][0]["percent"], "-50.00")
        self.assertEqual(result["charts"][0]["type"], "line")
        self.assertEqual([point["value"] for point in result["charts"][0]["points"]], ["0.30", "0.60"])
        self.assertEqual([point["label"] for point in result["charts"][0]["points"]], [
            "Разработка ПО / 01.01.2025 - 31.01.2025",
            "Разработка ПО / 01.02.2025 - 28.02.2025",
        ])
        self.assertEqual(self.movement_reads, 6)

    async def test_check_script_keeps_direction_uuid_for_overlapping_names(self):
        self.directions.append({"Ref_Key": OTHER, "Description": "Разработка ПО (новая)"})
        with self.assertRaisesRegex(ValueError, "неоднозначно"):
            await self.check_script("--direction", "Разработка ПО")
        self.assertEqual(self.movement_reads, 0)
        report = await self.check_script("--direction", DIRECTION, "--chart", "bar")
        self.assertEqual(report["direction"]["id"], DIRECTION)
        result = report["results"][0]
        self.assertEqual(result["data"]["rows"][0]["direction_id"], DIRECTION)
        self.assertEqual(result["charts"][0]["points"][0]["label"], "Разработка ПО / 01.01.2025 - 31.01.2025")
        self.assertEqual(self.movement_reads, 3)

    async def test_check_script_verifies_single_period_bar_chart(self):
        report = await self.check_script("--chart", "bar")
        chart = report["results"][0]["charts"][0]
        self.assertEqual(chart["type"], "bar")
        self.assertEqual(chart["points"][0]["value"], "0.30")
        self.assertEqual(chart["unit"], "ед. учёта")

    async def test_check_script_keeps_empty_result_null_and_does_not_invent_chart(self):
        self.rows = []
        report = await self.check_script("--chart", "bar")
        result = report["results"][0]
        self.assertIsNone(report["total_across_checked_organizations"])
        self.assertEqual(result["data"], {"rows": [], "total": None, "unit": "ед. учёта"})
        self.assertEqual(result["charts"], [])
        self.assertTrue(any("пуста" in warning for warning in result["warnings"]))

    async def test_check_script_does_not_compare_empty_period_with_zero(self):
        self.rows_by_period["2025-02-01"] = []
        report = await self.check_script("--compare-start", "2025-02-01", "--compare-end-exclusive", "2025-03-01", "--chart", "line")
        result = report["results"][0]
        self.assertEqual(result["comparisons"], [])
        self.assertEqual(result["charts"], [])

    async def test_check_script_preserves_upstream_errors_at_all_three_paths(self):
        self.rows_by_period["2025-02-01"] = [row(3, "0.60", Period="2025-02-15T12:00:00")]
        compare = ("--compare-start", "2025-02-01", "--compare-end-exclusive", "2025-03-01")
        for code in ("ODATA_AUTH", "TIMEOUT"):
            # При сравнении первые чтения графа и AgentService идут после двух и четырёх успешных чтений.
            for arguments, stage in (((), 1), ((), 2), ((), 3), (compare, 3), (compare, 5)):
                with self.subTest(code=code, stage=stage, comparison=bool(arguments)):
                    self.movement_reads = 0
                    self.fail_movement_on = stage
                    self.movement_failure = code
                    with self.assertRaises(BackendError) as caught:
                        await self.check_script(*arguments)
                    error = caught.exception
                    self.assertEqual(error.code, code)
                    self.assertEqual(error.retryable, code == "TIMEOUT")
                    self.assertEqual(error.details["stage"], "read" if code == "TIMEOUT" else "http")
                    if code == "TIMEOUT":
                        self.assertEqual(error.details["error_type"], "ReadTimeout")
                        self.assertEqual(error.details["attempts"], 1)
                    else:
                        self.assertEqual(error.details["upstream_status"], 401)
                    self.assertTrue(error.details["request_id"])
                    self.assertEqual(self.movement_reads, stage)

    async def test_check_script_reports_real_comparison_row_limit(self):
        self.reader.settings.odata_max_rows = 2
        self.rows_by_period["2025-02-01"] = [row(3, "0.60", Period="2025-02-15T12:00:00")]
        with self.assertRaises(BackendError) as caught:
            await self.check_script("--compare-start", "2025-02-01", "--compare-end-exclusive", "2025-03-01")
        self.assertEqual(caught.exception.code, "ROW_LIMIT")
        self.assertEqual(self.movement_reads, 3)

    async def test_check_script_retains_tools_mode_for_regression(self):
        report = await self.check_script("--planner-mode", "tools")
        self.assertEqual(report["planner_mode"], "tools")
        self.assertEqual(report["total_across_checked_organizations"], "0.30")
        self.assertEqual(report["results"][0]["verification"]["status"], "passed")

    async def test_check_script_rejects_corrupted_integrated_result(self):
        original = check_onec.AgentService.run
        self.rows_by_period["2025-02-01"] = [row(3, "0.60", Period="2025-02-15T12:00:00")]
        for corruption in ("data", "arguments", "verification", "comparison", "chart", "swapped_labels", "missing_label"):
            with self.subTest(corruption=corruption):
                async def corrupted(service, *args, **kwargs):
                    result = await original(service, *args, **kwargs)
                    if corruption == "data":
                        result.results[0]["data"]["total"] = "999.99"
                    elif corruption == "arguments":
                        result.results[0]["arguments"]["direction_id"] = OTHER
                    elif corruption == "verification":
                        result.verification.clear()
                    elif corruption == "comparison":
                        result.comparisons[0]["delta"] = "999.99"
                    elif corruption == "swapped_labels":
                        first, second = result.charts[0]["points"]
                        first["label"], second["label"] = second["label"], first["label"]
                    elif corruption == "missing_label":
                        result.charts[0]["points"][0].pop("label")
                    else:
                        result.charts[0]["points"][0]["value"] = "999.99"
                    return result

                with patch.object(check_onec.AgentService, "run", corrupted), self.assertRaises(ValueError):
                    await self.check_script("--compare-start", "2025-02-01", "--compare-end-exclusive", "2025-03-01", "--chart", "bar")

    async def test_check_script_rejects_bad_options_before_http(self):
        for arguments in (("--compare-start", "2025-02-01"), ("--chart", "line"),
                          ("--planner-mode", "tools", "--chart", "bar"),
                          ("--start", "2025-02-01", "--end-exclusive", "2025-01-01"),
                          ("--compare-start", "2025-01-01", "--compare-end-exclusive", "2025-02-01")):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                await self.check_script(*arguments)
        self.assertEqual(self.requests, [])

    async def test_check_script_rejects_unsupported_structured_dates_before_http(self):
        for left, right in (("1999-01-01", "1999-02-01"), ("1999-12-31", "2000-01-01"),
                            ("2099-12-31", "2100-01-01")):
            for prefix in ("--", "--compare-"):
                with self.subTest(left=left, right=right, prefix=prefix), self.assertRaisesRegex(ValueError, "2000.*2099"):
                    await self.check_script(prefix + "start", left, prefix + "end-exclusive", right)
        self.assertEqual(self.requests, [])

    async def test_check_script_accepts_structured_boundaries_and_legacy_dates(self):
        self.rows = []
        report = await self.check_script("--start", "2000-01-01", "--end-exclusive", "2000-01-02",
                                         "--compare-start", "2099-12-30", "--compare-end-exclusive", "2099-12-31")
        self.assertEqual(report["status"], "ok")
        report = await self.check_script("--planner-mode", "tools", "--start", "1999-01-01", "--end-exclusive", "1999-02-01")
        self.assertEqual(report["status"], "ok")

    async def test_discovery_bootstrap_and_schema_use_real_metadata(self):
        info = await self.backend.bootstrap()
        self.assertEqual(info.organizations[0]["id"], ORG)
        for operation, args in (("search_metrics", {"query": "поступления"}), ("resolve_dimension", {"dimension": "direction", "query": "Разработка ПО"}), ("get_entity_schema", {"entity_name": MOVEMENTS}), ("get_metric_definition", {"metric_id": METRIC_ID})):
            result = await self.backend.call(operation, args, context=self.context, timeout=30)
            self.assertTrue(result.data)

    async def test_large_counterparty_catalog_is_loaded_only_on_request(self):
        self.service.settings.odata_max_rows = 2
        self.counterparties = [{"Ref_Key": f"00000000-0000-0000-0000-{number:012d}", "Description": f"Контрагент {number}"} for number in range(3, 6)]
        await self.backend.bootstrap()
        self.assertEqual((await self.invoke()).data["total"], "0.30")
        self.assertFalse(any(request.url.path.endswith(CATALOGS["counterparty"]) for request in self.requests))
        result = await self.backend.call("resolve_dimension", {"dimension": "counterparty", "query": "Контрагент"}, context=self.context, timeout=30)
        self.assertEqual(len(result.data), 2)
        self.assertEqual(result.stats["truncated"], 1)
        self.assertFalse(result.complete)
        self.assertTrue(result.warnings)
        self.assertTrue(any(request.url.path.endswith(CATALOGS["counterparty"]) for request in self.requests))
        self.assertEqual((await self.invoke()).data["total"], "0.30")

    async def test_unpublished_counterparties_do_not_block_bootstrap(self):
        self.metadata_entities = ENTITIES - {CATALOGS["counterparty"]}
        info = await self.backend.bootstrap()
        self.assertNotIn(CATALOGS["counterparty"], info.allowed_entity_names)
        self.assertEqual((await self.invoke()).data["total"], "0.30")

    async def test_sequential_steps_receive_remaining_plan_budget(self):
        self.service.settings.odata_max_rows = 2
        self.rows = [row()]
        self.rows_by_period["2025-02-01"] = [row(3, Period="2025-02-15T12:00:00"), row(4, Period="2025-02-16T12:00:00")]
        tool, second = await self.accepted_two_period_plan()
        with patch.object(self.reader, "iter_pages", wraps=self.reader.iter_pages) as reads:
            first_result = await tool.ainvoke(self.args)
            second_result = await tool.ainvoke(second)
        self.assertTrue(first_result["ok"])
        self.assertEqual(second_result["error"]["code"], "ROW_LIMIT")
        self.assertNotIn("data", second_result)
        self.assertEqual([call.kwargs["max_rows"] for call in reads.call_args_list], [2, 1])

    async def test_parallel_steps_cannot_multiply_plan_budget(self):
        self.service.settings.odata_max_rows = 2
        self.rows_by_period["2025-02-01"] = [row(3, Period="2025-02-15T12:00:00"), row(4, Period="2025-02-16T12:00:00")]
        tool, second = await self.accepted_two_period_plan()
        with patch.object(self.reader, "iter_pages", wraps=self.reader.iter_pages) as reads:
            results = await asyncio.gather(tool.ainvoke(self.args), tool.ainvoke(second))
        self.assertEqual(sum(result["ok"] for result in results), 1)
        self.assertEqual(next(result for result in results if not result["ok"])["error"]["code"], "ROW_LIMIT")
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(reads.call_args.kwargs["max_rows"], 2)

    async def test_parallel_steps_and_duplicate_calls_share_budget(self):
        self.service.settings.odata_max_rows = 3
        self.rows = [row()]
        self.rows_by_period["2025-02-01"] = [row(3, Period="2025-02-15T12:00:00"), row(4, Period="2025-02-16T12:00:00")]
        tool, second = await self.accepted_two_period_plan()
        with patch.object(self.reader, "iter_pages", wraps=self.reader.iter_pages) as reads:
            first_result, duplicate, second_result = await asyncio.gather(tool.ainvoke(self.args), tool.ainvoke(self.args), tool.ainvoke(second))
        self.assertTrue(all(result["ok"] for result in (first_result, duplicate, second_result)))
        self.assertEqual(first_result, duplicate)
        self.assertEqual(first_result["stats"]["rows"] + second_result["stats"]["rows"], 3)
        self.assertEqual([call.kwargs["max_rows"] for call in reads.call_args_list], [3, 2])

    async def test_catalog_refresh_does_not_reload_fresh_metadata(self):
        await self.backend.bootstrap()
        self.requests.clear()
        self.service.cached_at = time.monotonic() - self.service.settings.onec_catalog_ttl_seconds - 1
        await self.backend.bootstrap()
        self.assertFalse(any(item.url.path.endswith("$metadata") for item in self.requests))
        self.assertTrue(any(item.url.path.endswith(CATALOGS["organization"]) for item in self.requests))

    async def test_schema_refresh_and_forced_refresh_reload_catalogs(self):
        await self.backend.bootstrap()
        self.requests.clear()
        self.service.metadata_cached_at = time.monotonic() - self.service.settings.onec_metadata_ttl_seconds - 1
        self.metadata_entities = ENTITIES - {CATALOGS["counterparty"]}
        info = await self.backend.bootstrap()
        self.assertNotIn(CATALOGS["counterparty"], info.allowed_entity_names)
        self.assertTrue(any(item.url.path.endswith(CATALOGS["organization"]) for item in self.requests))
        self.requests.clear()
        response = await self.backend.http.get("v1/bootstrap?refresh=true")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(item.url.path.endswith("$metadata") for item in self.requests))

    async def test_concurrent_bootstrap_refresh_is_shared(self):
        await asyncio.gather(*(self.backend.bootstrap() for _ in range(3)))
        self.assertEqual(sum(item.url.path.endswith("$metadata") for item in self.requests), 1)

    async def test_failed_catalog_refresh_does_not_publish_stale_data(self):
        await self.backend.bootstrap()
        self.service.cached_at = time.monotonic() - self.service.settings.onec_catalog_ttl_seconds - 1
        with patch.object(self.service, "load_dimension", side_effect=BackendError("TIMEOUT", "Тайм-аут.", True)):
            with self.assertRaises(BackendError) as caught:
                await self.backend.bootstrap()
        self.assertEqual(caught.exception.code, "TIMEOUT")

    async def test_changed_field_type_is_rejected_before_calculation(self):
        original = self.reader.get
        async def changed_schema(entity, *args, **kwargs):
            if entity == "$metadata":
                content = metadata_xml().replace(b'Name="Active" Type="Edm.Boolean"', b'Name="Active" Type="Edm.String"')
                return httpx.Response(200, content=content, headers={"DataServiceVersion": "3.0"})
            return await original(entity, *args, **kwargs)
        with patch.object(self.reader, "get", changed_schema):
            with self.assertRaises(BackendError) as caught:
                await self.invoke()
        self.assertEqual(caught.exception.code, "INVALID_SCHEMA")
        self.assertFalse(any(item.url.path.endswith(MOVEMENTS) for item in self.requests))

    async def test_counterparty_search_pushes_filter_and_uuid_to_odata(self):
        self.counterparties = [{"Ref_Key": OTHER, "Description": "ООО О'Брайен"}, {"Ref_Key": ORG, "Description": "Другой"}]
        for query in ("о'бра", OTHER):
            result = await self.backend.call("resolve_dimension", {"dimension": "counterparty", "query": query}, context=self.context, timeout=30)
            self.assertEqual([item["id"] for item in result.data], [OTHER])
            self.assertEqual(result.stats["truncated"], 0)
        predicates = [item.url.params["$filter"] for item in self.requests if item.url.path.endswith(CATALOGS["counterparty"])]
        self.assertTrue(any("о''бра" in predicate for predicate in predicates))
        self.assertTrue(any("Ref_Key eq guid'" in predicate for predicate in predicates))

    async def test_counterparty_search_preserves_e_yo_and_skips_superset_candidates(self):
        self.service.settings.onec_dimension_search_limit = 1
        self.counterparties = [{"Ref_Key": ORG, "Description": "ООО Палка"}, {"Ref_Key": OTHER, "Description": "ООО Ёлка"}]
        for query in ("елка", "ЁЛКА", "ё"):
            with self.subTest(query=query):
                result = await self.backend.call("resolve_dimension", {"dimension": "counterparty", "query": query}, context=self.context, timeout=30)
                self.assertEqual([item["id"] for item in result.data], [OTHER])
                self.assertTrue(result.complete)
                self.assertEqual(result.stats["truncated"], 0)

    async def test_one_candidate_is_not_unique_when_second_match_exists(self):
        self.service.settings.onec_dimension_search_limit = 1
        self.counterparties = [{"Ref_Key": ORG, "Description": "Елка"}, {"Ref_Key": OTHER, "Description": "Ёлка"}]
        result = await self.backend.call("resolve_dimension", {"dimension": "counterparty", "query": "елка"}, context=self.context, timeout=30)
        self.assertEqual(len(result.data), 1)
        self.assertFalse(result.complete)
        self.assertEqual(result.stats["truncated"], 1)
        self.assertTrue(result.warnings)

    async def test_search_budget_exhaustion_does_not_claim_complete_match_list(self):
        self.service.settings.odata_max_rows = 1
        self.counterparties = [{"Ref_Key": ORG, "Description": "Палка"}, {"Ref_Key": OTHER, "Description": "Елка"}]
        result = await self.backend.call("resolve_dimension", {"dimension": "counterparty", "query": "елка"}, context=self.context, timeout=30)
        self.assertEqual(result.data, [])
        self.assertFalse(result.complete)

    async def test_background_refresh_runs_without_requests_and_is_cancelled(self):
        self.service.settings.onec_metadata_refresh_seconds = 0.01
        self.service.settings.odata_page_size = 100
        app = create_app(self.service)
        original = self.service.snapshot
        attempts = 0
        async def refresh(**kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise BackendError("TIMEOUT", "Тайм-аут.", True)
            return await original(**kwargs)
        async def wait_ready():
            while self.service.cached is None:
                await asyncio.sleep(0.005)
        self.assertEqual(self.requests, [])
        with patch.object(self.service, "snapshot", refresh), self.assertLogs("onec_data", level="INFO") as captured:
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(wait_ready(), timeout=2)
                task = app.state.metadata_refresh_task
                self.assertFalse(task.done())
            self.assertTrue(task.cancelled())
        self.assertGreaterEqual(attempts, 2)
        self.assertTrue(any(item.url.path.endswith("$metadata") for item in self.requests))
        self.assertTrue(any(json.loads(item.getMessage())["event"] == "metadata_refresh_failed" for item in captured.records))

    async def test_schema_diff_survives_restart_and_records_rejected_type_change(self):
        with TemporaryDirectory() as folder:
            self.service.settings.onec_metadata_state_dir = Path(folder)
            first = OneCDataService(self.reader)
            await first.metadata()
            original = self.reader.get
            async def changed(entity, *args, **kwargs):
                if entity == "$metadata":
                    content = metadata_xml().replace(b'Name="Active" Type="Edm.Boolean"', b'Name="Active" Type="Edm.String"')
                    return httpx.Response(200, content=content, headers={"DataServiceVersion": "3.0"})
                return await original(entity, *args, **kwargs)
            with patch.object(self.reader, "get", changed):
                with self.assertRaises(BackendError):
                    await first.metadata(force_refresh=True)
                with self.assertRaises(BackendError):
                    await first.metadata()
                restarted = OneCDataService(self.reader)
                self.assertFalse(restarted.observed_metadata["accepted"])
            await restarted.metadata()
            events = [json.loads(line) for line in first.metadata_state.path.with_suffix(".changes.jsonl").read_text().splitlines()]
            self.assertEqual([item["event"] for item in events], ["metadata_initialized", "metadata_changed", "metadata_changed"])
            change = events[1]["diff"]["entities_changed"][MOVEMENTS]["fields_changed"]["Active"]
            self.assertEqual(change, {"before": "Edm.Boolean", "after": "Edm.String"})
            self.assertFalse(events[1]["accepted"])
            self.assertTrue(events[2]["accepted"])

    async def test_diff_tracks_unexposed_entity_without_widening_access(self):
        await self.backend.bootstrap()
        self.metadata_entities = ENTITIES | {"Catalog_Дополнительный"}
        with self.assertLogs("onec_data", level="INFO") as captured:
            await self.service.snapshot(force_refresh=True)
        events = [json.loads(item.getMessage()) for item in captured.records]
        changed = next(item for item in events if item["event"] == "metadata_changed")
        self.assertIn("Catalog_Дополнительный", changed["diff"]["entities_added"])
        self.assertNotIn("Catalog_Дополнительный", (await self.backend.bootstrap()).allowed_entity_names)

    async def test_late_page_failure_does_not_return_partial_sum(self):
        await self.backend.bootstrap()
        original = self.reader.get
        async def failed_page(entity, parameters=None, **kwargs):
            if entity == MOVEMENTS and parameters["$skip"] == 1:
                raise BackendError("TIMEOUT", "Время чтения истекло.", True,
                                   details={"stage": "read", "error_type": "ReadTimeout", "attempts": 1})
            return await original(entity, parameters, **kwargs)
        with patch.object(self.reader, "get", failed_page):
            with self.assertRaises(BackendError) as error:
                await self.invoke()
        self.assertEqual(error.exception.code, "TIMEOUT")
        self.assertEqual(error.exception.details["error_type"], "ReadTimeout")
        self.assertEqual(error.exception.details["request_id"], "test")

    async def test_demo_permission_is_checked_by_plan_and_service(self):
        context = replace(self.context, allow_demo_metrics=False)
        with self.assertRaises(BackendError) as error:
            await self.invoke(context=context)
        self.assertEqual(error.exception.code, "UNAPPROVED_METRIC")
        info = await self.backend.bootstrap()
        plan = {"metric_id": METRIC_ID, "organization_id": ORG, "semantic_version": info.metric["semantic_version"], "catalog_version": info.catalog_version, "steps": [{"step_id": "cash", "tool": "get_cash_receipts_by_direction", "arguments": self.args}]}
        denied = {tool.name: tool for tool in create_tools(self.backend, context)}
        self.assertEqual((await denied["submit_query_plan"].ainvoke({"plan": plan}))["error"]["code"], "UNAPPROVED_METRIC")
        allowed = {tool.name: tool for tool in create_tools(self.backend, self.context)}
        self.assertTrue((await allowed["submit_query_plan"].ainvoke({"plan": plan}))["ok"])
        result = await allowed["get_cash_receipts_by_direction"].ainvoke(self.args)
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["total"], "0.30")

    async def test_scope_and_unknown_arguments_are_rejected(self):
        for args, context in (({**self.args, "organization_id": OTHER}, self.context), (self.args, replace(self.context, base_id="another")), ({**self.args, "url": "https://other.invalid"}, self.context)):
            with self.assertRaises(BackendError):
                await self.invoke(args=args, context=context)
        self.assertFalse(any(request.url.path.endswith(MOVEMENTS) for request in self.requests))

    async def test_response_outside_period_or_scope_is_not_counted(self):
        for change in ({"Period": "2025-02-01T00:00:00"}, {"Active": False}, {"Организация_Key": OTHER}, {"Сумма": None}, {"Сумма": "NaN"}):
            self.rows = [row(**change)]
            with self.assertRaises(BackendError) as error:
                await self.invoke()
            self.assertEqual(error.exception.code, "INVALID_API_RESPONSE")

    async def test_row_limit_never_returns_partial_money(self):
        self.service.settings.odata_max_rows = 1
        with self.assertRaises(BackendError) as error:
            await self.invoke()
        self.assertEqual(error.exception.code, "ROW_LIMIT")

    async def test_empty_selection_is_not_zero(self):
        self.rows = []
        result = await self.invoke()
        self.assertEqual(result.data["rows"], [])
        self.assertIsNone(result.data["total"])
        self.assertTrue(result.warnings)

    async def test_duplicate_record_keys_do_not_double_count(self):
        self.rows = [row(), row()]
        with self.assertRaises(BackendError) as error:
            await self.invoke()
        self.assertIn(error.exception.code, {"INVALID_API_RESPONSE", "INCOMPLETE_DATA"})

    async def test_next_link_does_not_silently_truncate_data(self):
        await self.backend.bootstrap()
        async def next_page(*args, **kwargs):
            return httpx.Response(200, json={"value": [row()], "odata.nextLink": "https://other.invalid/private"})
        with patch.object(self.reader, "get", next_page):
            with self.assertRaises(BackendError) as error:
                await self.invoke()
            self.assertEqual(error.exception.code, "INCOMPLETE_DATA")

    async def test_required_filters_and_period_limit_are_enforced(self):
        for changes in ({"filters": {"active": False}}, {"filters": {"currency": "RUB"}}, {"period": {"start": "2023-01-01", "end_exclusive": "2025-02-01"}}):
            with self.assertRaises(BackendError) as error:
                await self.invoke(args={**self.args, **changes})
            self.assertEqual(error.exception.code, "INVALID_ARGUMENTS")

    async def test_draft_cannot_be_enabled_by_demo_flag(self):
        info = await self.backend.bootstrap()
        with TemporaryDirectory() as folder:
            path = Path(folder) / "catalog.toml"
            text = DEFAULT_CATALOG.read_text(encoding="utf-8")
            path.write_text(text.replace('approval = "demo"', 'approval = "draft"', 1), encoding="utf-8")
            self.reader.settings.onec_semantic_catalog = path
            self.app.state.service = OneCDataService(self.reader)
        self.assertNotIn(METRIC_ID, (await self.backend.bootstrap()).allowed_metric_ids)
        with self.assertRaises(BackendError) as error:
            await self.invoke()
        self.assertEqual(error.exception.code, "UNAPPROVED_METRIC")
        plan = {"metric_id": METRIC_ID, "organization_id": ORG, "semantic_version": info.metric["semantic_version"],
                "catalog_version": info.catalog_version, "steps": [
                    {"step_id": "cash", "tool": "get_cash_receipts_by_direction", "arguments": self.args}]}
        tools = {tool.name: tool for tool in create_tools(self.backend, self.context)}
        result = await tools["submit_query_plan"].ainvoke({"plan": plan})
        self.assertEqual(result["error"]["code"], "UNAPPROVED_METRIC")
        self.assertEqual(self.movement_reads, 0)

    async def test_http_token_is_required_when_configured(self):
        self.service.settings.onec_data_token = SecretStr("internal-secret")
        with self.assertRaises(BackendError):
            await self.backend.bootstrap()

    async def test_upstream_error_is_sanitized(self):
        await self.backend.bootstrap()
        async def failed_get(*args, **kwargs):
            raise BackendError("ODATA_AUTH", "Проверьте доступ.")
        with patch.object(self.reader, "get", failed_get):
            with self.assertRaises(BackendError) as error:
                await self.invoke()
            self.assertEqual(error.exception.code, "ODATA_AUTH")
            self.assertNotIn("test-password", str(error.exception))


class CheckScriptCliTests(unittest.TestCase):
    def test_check_script_cli_prints_json_only_on_success(self):
        output = io.StringIO()
        with (patch.object(check_onec, "load_dotenv"), redirect_stdout(output),
              patch.object(check_onec, "check", return_value={"status": "ok"}) as execute):
            check_onec.main(["--allow-demo"])
        self.assertEqual(json.loads(output.getvalue()), {"status": "ok"})
        self.assertEqual(execute.await_args.args[0].planner_mode, "structured")

    def test_check_script_cli_reports_failure_and_nonzero_exit(self):
        output, diagnostics = io.StringIO(), io.StringIO()
        failure = BackendError("ODATA_AUTH", "Проверьте доступ.", details={"stage": "http", "upstream_status": 401})
        with (patch.object(check_onec, "load_dotenv"), redirect_stdout(output), redirect_stderr(diagnostics),
              patch.object(check_onec, "check", side_effect=failure), self.assertRaises(SystemExit) as caught):
            check_onec.main(["--allow-demo"])
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("ODATA_AUTH", diagnostics.getvalue())
        self.assertIn('"upstream_status": 401', diagnostics.getvalue())
