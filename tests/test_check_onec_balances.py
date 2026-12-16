"""Проверки команды сверки задолженности с локальным транспортом OData."""

from unittest.mock import patch
from uuid import UUID

import httpx

from agent.evaluation import Expected, grade, read_cases
from backend.integrations.onec_data_backend import OneCDataBackend
from scripts import check_onec
from services.onec_data.models import BALANCES, BALANCES_METRIC_ID, CATALOGS, SUPPLIER_BALANCES, SUPPLIER_BALANCES_METRIC_ID
from tests.test_onec_balances import A, AS_OF, B, C, GROUPS, OPERATION, ORG, BalanceFixture, balance
from tests.test_onec_suppliers import SUPPLIER_OPERATION, SupplierFixture
from tools import BackendError


class LocalCommand:
    async def run_check(self, *arguments):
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

    async def grouped_answer(self, metric):
        """Получить ответ для независимой проверки заголовка, подписей и источника."""
        captured = []
        original = check_onec.AgentService.run

        async def capture(service, *args, **kwargs):
            result = await original(service, *args, **kwargs)
            captured.append(result)
            return result

        with patch.object(check_onec.AgentService, "run", capture):
            await self.run_check("--metric", metric, "--as-of", "2025-02-01", "--by-counterparty", "--chart", "bar")
        result, = captured
        return result


class BalanceCheckTests(LocalCommand, BalanceFixture):
    async def check_balances(self, *arguments):
        return await self.run_check("--metric", "balances", "--as-of", "2025-02-01", *arguments)

    async def test_grade_checks_the_balance_source_and_group_labels(self):
        cases = read_cases("evals/onec/balances-live.jsonl")
        self.assertEqual(len(cases), 3)
        self.assertTrue(all(case.expect.tools == [OPERATION] and case.expect.source_kind == "odata" for case in cases))
        result = await self.grouped_answer("balances")
        expected = Expected(status="completed", verified=True, source_kind="odata", chart_type="bar")
        self.assertTrue(grade(result, expected)["passed"])
        for field in ("as_of", "function", "entity", "counterparty_ids", "dimensions", "timezone",
                      "mandatory_filters", "group_by"):
            with self.subTest(field=field):
                source = result.results[0]["sources"][0]
                with patch.dict(source, {field: None}):
                    self.assertFalse(grade(result, expected)["checks"]["provenance"])
        left, right = result.charts[0]["points"]
        left["label"], right["label"] = right["label"], left["label"]
        self.assertFalse(grade(result, expected)["checks"]["chart_labels"])

    async def test_wrong_register_is_rejected_by_both_modes(self):
        original = self.service.call

        async def changed(request):
            result = await original(request)
            if request.operation == OPERATION and request.max_rows is not None:
                result.sources[0]["entity"] = "ДругойРегистр"
            return result

        for mode in ("structured", "tools"):
            with self.subTest(mode=mode), patch.object(self.service, "call", changed):
                with self.assertRaises(BackendError) as caught:
                    await self.check_balances("--planner-mode", mode)
                self.assertEqual(caught.exception.code, "INVALID_RESULT")

    async def test_total_is_a_point_in_time_checked_against_positive_groups(self):
        for mode in ("structured", "tools"):
            with self.subTest(mode=mode):
                report = await self.check_balances("--planner-mode", mode)
                self.assertEqual(report["operation"], OPERATION)
                self.assertEqual(report["metric_id"], BALANCES_METRIC_ID)
                self.assertEqual(report["as_of"], AS_OF)
                self.assertNotIn("period", report)
                self.assertEqual(report["total_across_checked_organizations"], "20.00")
                result = report["results"][0]
                self.assertEqual(result["balance_check"], {"status": "passed", "groups_checked": 2})
                self.assertNotIn("period_results", result)
                self.assertEqual(result["data"]["total"], "20.00")
                self.assertEqual(result["agent_status"], "completed")
                self.assertEqual(result["backend_integration_status"], "completed")
                self.assertEqual(result["sources"][0]["function"], "Balance")

    async def test_exact_name_with_overlapping_candidates_keeps_uuid_and_as_of(self):
        self.catalogs[CATALOGS["counterparty"]][B] = "Альфа-Трейд"
        report = await self.check_balances("--counterparty", "Альфа", "--by-counterparty", "--chart", "bar")
        self.assertEqual(report["counterparty"]["id"], A)
        self.assertEqual(report["group_by"], GROUPS)
        result = report["results"][0]
        self.assertEqual(result["sources"][0]["counterparty_ids"], [A])
        self.assertEqual(result["sources"][0]["as_of"], AS_OF)
        self.assertEqual(result["data"]["total"], "12.50")
        self.assertEqual([point["label"] for point in result["charts"][0]["points"]], ["Альфа"])

    async def test_partial_or_ambiguous_name_cannot_pick_another_buyer(self):
        with self.assertRaisesRegex(ValueError, "точное имя"):
            await self.check_balances("--counterparty", "Альф")
        self.catalogs[CATALOGS["counterparty"]][B] = "Альфа"
        with self.assertRaisesRegex(ValueError, "неоднозначен"):
            await self.check_balances("--counterparty", "Альфа")
        self.reader.settings.onec_dimension_search_limit = 1
        with self.assertRaises(BackendError) as caught:
            await self.check_balances("--counterparty", "Альфа")
        self.assertEqual(caught.exception.code, "INCOMPLETE_DATA")
        self.assertEqual(self.balance_paths, [])
        report = await self.check_balances("--counterparty", B)
        self.assertEqual(report["total_across_checked_organizations"], "7.50")

    async def test_advances_and_missing_balances_are_distinct(self):
        self.balances = [balance(1, C, "-1.00")]
        for key, expected in ((C, "0.00"), (A, None)):
            with self.subTest(key=key):
                report = await self.check_balances("--counterparty", key, "--by-counterparty", "--chart", "bar")
                self.assertEqual(report["total_across_checked_organizations"], expected)
                result = report["results"][0]
                self.assertEqual(result["data"]["rows"], [])
                self.assertEqual(result["charts"], [])
                self.assertEqual(result["balance_check"]["groups_checked"], 0)

    async def test_grouped_balances_keep_namesakes_separate_in_both_modes(self):
        self.catalogs[CATALOGS["counterparty"]][B] = "Альфа"
        report = await self.check_balances("--by-counterparty", "--chart", "bar")
        points = report["results"][0]["charts"][0]["points"]
        self.assertEqual([point["label"] for point in points], [f"Альфа ({A})", f"Альфа ({B})"])
        tools = await self.check_balances("--planner-mode", "tools", "--by-counterparty")
        self.assertEqual(tools["results"][0]["data"], report["results"][0]["data"])

    async def test_group_discrepancies_are_detected_before_agent_call(self):
        original = self.service.call
        for corruption in ("source", "duplicate", "sum", "count", "incomplete"):
            with self.subTest(corruption=corruption):
                async def corrupted(request):
                    result = await original(request)
                    if request.operation == OPERATION and request.arguments["group_by"]:
                        if corruption == "source":
                            result.sources[0]["function"] = "Turnovers"
                        elif corruption == "duplicate":
                            result.data["rows"][1]["counterparty_id"] = result.data["rows"][0]["counterparty_id"]
                        elif corruption == "sum":
                            result.data["rows"][0]["value"] = "999.99"
                        elif corruption == "count":
                            result.stats["rows"] += 1
                        else:
                            return result.model_copy(update={"complete": False})
                    return result

                with (patch.object(self.service, "call", corrupted),
                      patch.object(check_onec.AnalyticsAgent, "arun") as agent,
                      self.assertRaises(BackendError if corruption == "incomplete" else ValueError)):
                    await self.check_balances()
                agent.assert_not_called()

    async def test_integrated_source_or_chart_substitution_is_rejected(self):
        original = check_onec.AgentService.run
        for field in ("as_of", "counterparty_ids", "mandatory_filters", "label"):
            with self.subTest(field=field):
                async def corrupted(service, *args, **kwargs):
                    result = await original(service, *args, **kwargs)
                    if field == "label":
                        first, second = result.charts[0]["points"]
                        first["label"], second["label"] = second["label"], first["label"]
                    elif field == "mandatory_filters":
                        result.sources[0][field] = {}
                    else:
                        result.sources[0][field] = [C] if field == "counterparty_ids" else "2025-01-01T00:00:00+03:00"
                    return result

                with patch.object(check_onec.AgentService, "run", corrupted), self.assertRaises(ValueError):
                    await self.check_balances("--by-counterparty", "--chart", "bar")

    async def test_chart_does_not_silently_truncate_groups(self):
        keys = [str(UUID(int=n)) for n in range(20, 45)]
        self.reader.settings.odata_page_size = 100
        self.catalogs[CATALOGS["counterparty"]] = dict.fromkeys(keys, "Покупатель")
        self.balances = [balance(i, key, "1.00") for i, key in enumerate(keys, 1)]
        with self.assertRaisesRegex(ValueError, "24"):
            await self.check_balances("--by-counterparty", "--chart", "bar")
        report = await self.check_balances("--by-counterparty")
        self.assertEqual(len(report["results"][0]["data"]["rows"]), 25)

    async def test_invalid_options_stop_before_http(self):
        for arguments in (("--metric", "balances"), ("--metric", "sales", "--by-counterparty"),
                          ("--counterparty", A), ("--as-of", "2025-02-01")):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                await self.run_check(*arguments)
        for arguments in (("--start", "2025-01-01"), ("--end-exclusive", "2025-02-01"),
                          ("--compare-start", "2025-01-01"), ("--compare-end-exclusive", "2025-02-01"),
                          ("--direction", "Обучение"), ("--limit", "3"), ("--counterparty", " "),
                          ("--organization", ""), ("--organization", "неизвестная"),
                          ("--as-of", "1999-12-31"), ("--as-of", "2025-02-29"), ("--as-of", "20250201"),
                          ("--chart", "bar"), ("--by-counterparty", "--chart", "line"),
                          ("--by-counterparty", "--chart", "bar", "--planner-mode", "tools")):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                await self.check_balances(*arguments)
        self.assertEqual(self.requests, [])


class SupplierCheckTests(LocalCommand, SupplierFixture):
    async def check_payables(self, *arguments):
        return await self.run_check("--metric", "payables", "--as-of", "2025-02-01", *arguments)

    async def test_grade_rejects_customer_register_and_chart_title_for_payables(self):
        result = await self.grouped_answer("payables")
        expected = Expected(status="completed", tools=[SUPPLIER_OPERATION], verified=True,
                            source_kind="odata", totals=["42.00"], chart_type="bar")
        self.assertTrue(grade(result, expected)["passed"])
        with patch.dict(result.results[0]["sources"][0], {"entity": BALANCES}):
            self.assertFalse(grade(result, expected)["checks"]["provenance"])
        with patch.dict(result.charts[0], {"title": check_onec.TITLES[OPERATION]}):
            self.assertFalse(grade(result, expected)["checks"]["chart_title"])

    async def test_payables_use_supplier_register_for_all_calls_in_both_modes(self):
        for mode in ("structured", "tools"):
            with self.subTest(mode=mode):
                report = await self.check_payables("--planner-mode", mode)
                self.assertEqual(report["operation"], SUPPLIER_OPERATION)
                self.assertEqual(report["metric_id"], SUPPLIER_BALANCES_METRIC_ID)
                self.assertEqual(report["as_of"], AS_OF)
                self.assertEqual(report["total_across_checked_organizations"], "42.00")
                result, = report["results"]
                self.assertEqual(result["balance_check"], {"status": "passed", "groups_checked": 2})
                self.assertEqual(result["sources"][0]["entity"], SUPPLIER_BALANCES)
                self.assertEqual(result["agent_status"], "completed")
                self.assertEqual(result["backend_integration_status"], "completed")
        self.assertTrue(self.supplier_paths)
        self.assertFalse(self.balance_paths)

    async def test_supplier_filter_name_uuid_and_chart(self):
        for query in ("Альфа", A):
            with self.subTest(query=query):
                report = await self.check_payables("--counterparty", query, "--by-counterparty", "--chart", "bar")
                result, = report["results"]
                self.assertEqual(result["sources"][0]["counterparty_ids"], [A])
                self.assertEqual(result["sources"][0]["group_by"], GROUPS)
                self.assertEqual(result["data"]["total"], "31.25")
                chart, = result["charts"]
                self.assertIn("поставщик", chart["title"].casefold())
                self.assertEqual(chart["points"][0]["label"], "Альфа")
                self.assertEqual(chart["points"][0]["value"], "31.25")
        self.assertFalse(self.balance_paths)

    async def test_no_fallback_to_customer_on_missing_supplier_register(self):
        self.xml = self.xml.replace(f'EntitySet Name="{SUPPLIER_BALANCES}"', 'EntitySet Name="Missing"')
        with self.assertRaises(BackendError) as caught:
            await self.check_payables()
        self.assertEqual(caught.exception.code, "METRIC_NOT_FOUND")
        self.assertFalse(self.balance_paths or self.supplier_paths)

    async def test_customer_register_in_either_direct_call_stops_before_agent(self):
        original = self.service.call
        for groups in ([], GROUPS):
            with self.subTest(groups=groups):
                async def changed(request):
                    result = await original(request)
                    if request.operation == SUPPLIER_OPERATION and request.arguments["group_by"] == groups:
                        result.sources[0]["entity"] = BALANCES
                    return result

                with (patch.object(self.service, "call", changed),
                      patch.object(check_onec.AnalyticsAgent, "arun") as agent,
                      self.assertRaisesRegex(ValueError, "Источник задолженности")):
                    await self.check_payables()
                agent.assert_not_called()

    async def test_swapping_plan_source_or_chart_to_customer_is_rejected(self):
        original = check_onec.AgentService.run
        for field in ("metric_id", "tool", "source", "semantic_version", "title", "label"):
            with self.subTest(field=field):
                async def changed(service, *args, **kwargs):
                    result = await original(service, *args, **kwargs)
                    if field == "metric_id":
                        result.plan["metric_id"] = BALANCES_METRIC_ID
                    elif field == "tool":
                        result.plan["steps"][0]["tool"] = OPERATION
                    elif field == "source":
                        result.sources[0]["entity"] = BALANCES
                    elif field == "semantic_version":
                        result.results[0]["sources"][0]["semantic_version"] = "customer-balances-v1"
                    elif field == "title":
                        result.charts[0]["title"] = check_onec.TITLES[OPERATION]
                    else:
                        first, second = result.charts[0]["points"]
                        first["label"], second["label"] = second["label"], first["label"]
                    return result

                with patch.object(check_onec.AgentService, "run", changed), self.assertRaises(ValueError):
                    await self.check_payables("--by-counterparty", "--chart", "bar")

    async def test_payables_reject_period_and_unsupported_options_before_http(self):
        for arguments in (("--start", "2025-01-01"), ("--compare-start", "2025-02-01"),
                          ("--direction", "Обучение"), ("--limit", "3"), ("--counterparty", " "),
                          ("--as-of", "2025-02-30"), ("--chart", "bar"), ("--by-counterparty", "--chart", "line")):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                await self.check_payables(*arguments)
        self.assertFalse(self.requests)
