"""Проверки команды продаж и топа с локальным транспортом OData."""

from datetime import date
from unittest.mock import patch

import httpx

from agent import AgentSettings, AnalyticsAgent
from agent.evaluation import Expected, grade, read_cases
from backend.integrations.onec_data_backend import OneCDataBackend
from scripts import check_onec
from services.onec_data.models import CATALOGS, SALES, SALES_METRIC_ID
from tests.test_onec_sales import A, C, DIRECTION, JANUARY, ORG, RANKING, TURNOVERS, SalesFixture, sale
from tools import BackendError


class SalesCheckTests(SalesFixture):
    async def run_check(self, *arguments):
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

    async def test_sales_without_direction_and_with_two_periods(self):
        self.sales.append(sale(8, A, "14.00", Period="2025-02-15T12:00:00"))
        report = await self.run_check("--metric", "sales", "--chart", "line",
                                      "--compare-start", "2025-02-01", "--compare-end-exclusive", "2025-03-01")
        self.assertEqual(report["operation"], TURNOVERS)
        self.assertEqual(report["metric_id"], SALES_METRIC_ID)
        self.assertIsNone(report["direction"])
        self.assertEqual(report["total_across_checked_organizations"], "28.00")
        result = report["results"][0]
        self.assertEqual(result["verification"]["status"], "passed")
        self.assertEqual(result["comparisons"][0]["percent"], "100.00")
        self.assertEqual([point["value"] for point in result["charts"][0]["points"]], ["28.00", "14.00"])
        self.assertEqual(len(self.reads(SALES)), 6)

    async def test_filtered_sales_preserve_uuid_and_chart_title(self):
        report = await self.run_check("--metric", "sales", "--direction", DIRECTION, "--chart", "bar")
        self.assertEqual(report["direction"]["id"], DIRECTION)
        result = report["results"][0]
        self.assertEqual(result["data"]["total"], "13.00")
        self.assertEqual(result["charts"][0]["points"][0]["label"], "Разработка ПО / 01.01.2025 - 31.01.2025")

    async def test_top_rows_and_total_are_checked_against_all_groups(self):
        report = await self.run_check("--metric", "top", "--limit", "2", "--chart", "bar")
        self.assertEqual(report["operation"], RANKING)
        self.assertEqual(report["total_across_checked_organizations"], "28.00")
        result = report["results"][0]
        rows = result["data"]["rows"]
        self.assertEqual(result["ranking_check"], {"status": "passed", "limit": 2, "groups_checked": 3})
        self.assertEqual([(row["rank"], row["counterparty_id"]) for row in rows], [(1, A), (2, C)])
        self.assertEqual([point["label"] for point in result["charts"][0]["points"]], ["Альфа", "Гамма"])
        self.assertEqual(len(self.reads(SALES)), 4)

    async def test_top_check_and_grader_distinguish_namesakes_with_equal_amounts(self):
        self.catalogs[CATALOGS["counterparty"]][C] = "Альфа"
        report = await self.run_check("--metric", "top", "--limit", "2", "--chart", "bar")
        points = report["results"][0]["charts"][0]["points"]
        self.assertEqual([point["label"] for point in points], [f"Альфа ({A})", f"Альфа ({C})"])
        result = await self.ranking_answer(2, "январь 2025")
        expected = Expected(status="completed", chart_type="bar")
        self.assertTrue(grade(result, expected)["passed"])
        result.charts[0]["points"].reverse()
        self.assertFalse(grade(result, expected)["checks"]["chart_labels"])

    async def test_live_top_reference_rejects_reassigned_amounts_and_labels(self):
        case = next(case for case in read_cases("evals/onec/sales-live.jsonl") if case.id == "live-top5-q1")
        rows = case.expect.rows
        self.assertEqual(len(rows), 5)
        self.catalogs[CATALOGS["counterparty"]] = {row["counterparty_id"]: row["counterparty_name"] for row in rows}
        self.assertEqual(len(self.catalogs[CATALOGS["counterparty"]]), 5)
        self.sales = [sale(row["rank"], row["counterparty_id"], row["value"]) for row in rows]
        result = await self.ranking_answer(5, "Q1 2025")
        expected = Expected(status="completed", rows=rows, chart_type=case.expect.chart_type)
        self.assertTrue(grade(result, expected)["passed"])
        for fields in (("counterparty_id",), ("counterparty_name",), ("counterparty_id", "counterparty_name"), ()):
            with self.subTest(fields=fields):
                changed = result.model_copy(deep=True)
                first, second = changed.results[0]["data"]["rows"][:2]
                for field in fields:
                    first[field], second[field] = second[field], first[field]
                if "counterparty_name" in fields or not fields:
                    left, right = changed.charts[0]["points"][:2]
                    left["label"], right["label"] = right["label"], left["label"]
                score = grade(changed, expected)
                self.assertFalse(score["passed"])
                self.assertTrue(score["checks"]["chart_values"])
                self.assertFalse(score["checks"]["rows" if fields else "chart_labels"])

    async def test_tools_mode_checks_metric_history_before_calculation_and_labels_namesakes(self):
        self.catalogs[CATALOGS["counterparty"]][C] = "Альфа"
        context = await self.context()
        definition = (await self.backend.call("get_metric_definition", {"metric_id": SALES_METRIC_ID},
                                              context=context, timeout=10)).data
        args = {"metric_id": SALES_METRIC_ID, "organization_id": ORG, "period": JANUARY, "limit": 2}
        plan = {"metric_id": SALES_METRIC_ID, "organization_id": ORG,
                "semantic_version": definition["semantic_version"], "catalog_version": definition["catalog_version"],
                "steps": [{"step_id": "top", "tool": RANKING, "arguments": args}]}
        agent = AnalyticsAgent(check_onec.CheckPlanner(plan=plan), self.backend, settings=AgentSettings(planner_mode="tools"))
        options = {"current_date": date(2026, 1, 1), "selected_organization_id": ORG,
                   "history": "user: Какая выручка?\nassistant: Показать продажи?"}
        rejected = await agent.arun("За январь 2025", context, **options)
        self.assertEqual(rejected.error["code"], "UNSUPPORTED_METRIC")
        ambiguous = await agent.arun("Продажи и выручка за январь 2025", context, **options)
        self.assertEqual(ambiguous.status, "needs_clarification")
        self.assertIsNone(ambiguous.plan)
        self.assertEqual(self.reads(SALES), [])
        result = await agent.arun("Покажи топ-2 по продажам, а не выручке за январь 2025", context, **options)
        self.assertEqual(result.status, "completed", result.message)
        for key in (A, C):
            self.assertIn(f"Альфа ({key})", result.message)

    async def test_grader_checks_sales_sources_and_ranking_without_summing_the_subset(self):
        original = check_onec.AgentService.run
        captured = []

        async def capture(service, *args, **kwargs):
            result = await original(service, *args, **kwargs)
            captured.append(result)
            return result

        with patch.object(check_onec.AgentService, "run", capture):
            await self.run_check("--metric", "sales", "--direction", DIRECTION)
            await self.run_check("--metric", "top", "--limit", "2")
        for result in captured:
            expected = Expected(status="completed", verified=True, source_kind="odata")
            self.assertTrue(grade(result, expected)["passed"])
            source = result.results[0]["sources"][0]
            source["mandatory_filters"]["movement_kind"] = "Поступление"
            self.assertFalse(grade(result, expected)["checks"]["provenance"])
            result.verification["checks"]["table_totals"] = False
            self.assertFalse(grade(result, expected)["checks"]["verification"])

    async def test_tools_mode_supports_both_operations(self):
        for metric in ("sales", "top"):
            with self.subTest(metric=metric):
                report = await self.run_check("--metric", metric, "--direction", DIRECTION, "--planner-mode", "tools")
                self.assertEqual(report["total_across_checked_organizations"], "13.00")
                self.assertEqual(report["results"][0]["backend_integration_status"], "completed")

    async def test_top_empty_and_zero_are_distinct(self):
        self.sales = []
        empty = await self.run_check("--metric", "top", "--chart", "bar")
        self.assertIsNone(empty["total_across_checked_organizations"])
        self.assertEqual(empty["results"][0]["charts"], [])
        self.sales = [sale(1, A, "0.00")]
        zero = await self.run_check("--metric", "top", "--chart", "bar")
        self.assertEqual(zero["total_across_checked_organizations"], "0.00")
        self.assertEqual(zero["results"][0]["charts"][0]["points"][0]["value"], "0.00")

    async def test_top_rejects_wrong_ranking_or_full_turnover_even_if_calls_agree(self):
        original = self.service.call
        for corruption in ("order", "total", "rank", "name"):
            with self.subTest(corruption=corruption):
                async def corrupted(request):
                    result = await original(request)
                    if request.operation == RANKING:
                        rows = result.data["rows"]
                        if corruption == "order":
                            rows.reverse()
                            rows[0]["rank"], rows[1]["rank"] = 1, 2
                        elif corruption == "total":
                            result.data["total"] = "20.00"
                        elif corruption == "rank":
                            rows[0]["rank"] = 2
                        else:
                            rows[0]["counterparty_name"] = "Другой контрагент"
                    return result

                with patch.object(self.service, "call", corrupted), self.assertRaisesRegex(ValueError, "группировкой"):
                    await self.run_check("--metric", "top", "--limit", "2")

    async def test_sales_unavailable_does_not_fall_back_to_receipts(self):
        del self.entities[SALES]
        with self.assertRaises(BackendError) as caught:
            await self.run_check("--metric", "sales")
        self.assertEqual(caught.exception.code, "METRIC_NOT_FOUND")
        self.assertEqual(self.reads(SALES), [])

    async def test_bad_options_are_rejected_before_network(self):
        for arguments in (("--metric", "sales", "--limit", "1"), ("--metric", "sales", "--direction", " "),
                          ("--metric", "top", "--limit", "0"), ("--metric", "top", "--limit", "101"),
                          ("--metric", "top", "--chart", "line"), ("--metric", "top", "--chart", "bar", "--limit", "25"),
                          ("--metric", "top", "--compare-start", "2025-02-01", "--compare-end-exclusive", "2025-03-01")):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                await self.run_check(*arguments)
        self.assertEqual(self.requests, [])
