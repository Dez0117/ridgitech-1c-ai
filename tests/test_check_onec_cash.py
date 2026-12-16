"""Проверки команды денежных метрик с локальными HTTP-транспортами и контрольными планами."""

from unittest.mock import patch

from scripts import check_onec
from services.onec_data.models import BALANCES, CASH_BALANCE, MOVEMENTS
from tests.test_check_onec_balances import LocalCommand
from tests.test_onec_cash import CashFixture, DIRECTION
from tests.test_onec_cash_balance import AS_OF, CashBalanceFixture, cash_balance
from tools import BackendError


COMPARE = ("--compare-start", "2025-02-01", "--compare-end-exclusive", "2025-03-01")
SNAPSHOT = ("--metric", "cash-balance", "--as-of", "2025-02-01")


class FlowCommandTests(LocalCommand, CashFixture):
    async def test_flows_compare_all_directions_without_implicit_filter_in_both_modes(self):
        for mode in ("structured", "tools"):
            for metric, operation, totals, delta in (
                ("outflows", "get_cash_outflows", ["40.00", "25.00"], "15.00"),
                ("net-flow", "get_net_cash_flow", ["60.00", "-15.00"], "75.00"),
            ):
                with self.subTest(mode=mode, metric=metric):
                    report = await self.run_check("--metric", metric, "--planner-mode", mode, *COMPARE)
                    self.assertIsNone(report["direction"])
                    self.assertEqual(report["operation"], operation)
                    result, = report["results"]
                    self.assertEqual(result["backend_integration_status"], "completed")
                    self.assertEqual(result["agent_status"], "completed")
                    self.assertEqual(result["comparisons"][0]["delta"], delta)
                    self.assertEqual([row["data"]["total"] for row in result["period_results"]], totals)
                    self.assertEqual(result["sources"][0]["entity"], MOVEMENTS)
                    if metric == "net-flow":
                        self.assertEqual(result["data"]["inflows"], "100.00")
                        self.assertEqual(result["data"]["outflows"], "40.00")
                    else:
                        self.assertEqual(result["sources"][0]["mandatory_filters"]["movement_kind"], "Выбытие")

    async def test_direction_name_and_uuid_are_preserved_on_the_chart(self):
        for metric, direction, values in (("outflows", DIRECTION, ["30.00", "25.00"]),
                                          ("net-flow", "Разработка ПО", ["70.00", "-15.00"])):
            with self.subTest(metric=metric):
                report = await self.run_check("--metric", metric, "--direction", direction, "--chart", "line", *COMPARE)
                result, = report["results"]
                self.assertEqual(result["sources"][0]["direction_id"], DIRECTION)
                chart, = result["charts"]
                self.assertEqual([point["value"] for point in chart["points"]], values)
                self.assertEqual(chart["points"][0]["label"], "Разработка ПО / 01.01.2025 - 31.01.2025")

    async def test_partial_direction_stops_before_reading_any_movements(self):
        with self.assertRaisesRegex(ValueError, "полное название"):
            await self.run_check("--metric", "outflows", "--direction", "Разраб")
        self.assertFalse(self.reads(MOVEMENTS))

    async def test_empty_period_is_not_presented_as_zero(self):
        self.movements.clear()
        report = await self.run_check("--metric", "net-flow", *COMPARE, "--chart", "line")
        result, = report["results"]
        self.assertIsNone(report["total_across_checked_organizations"])
        self.assertEqual(result["comparisons"], [])
        self.assertEqual(result["charts"], [])
        for key in ("total", "inflows", "outflows"):
            self.assertIsNone(result["data"][key])

    async def test_empty_period_cannot_include_fabricated_inflows(self):
        self.movements.clear()
        original = self.service.call

        async def changed(request):
            result = await original(request)
            if request.operation == "get_net_cash_flow":
                result.data["inflows"] = "999.99"
            return result

        with (patch.object(self.service, "call", changed),
              patch.object(check_onec.AnalyticsAgent, "arun") as agent, self.assertRaises(ValueError)):
            await self.run_check("--metric", "net-flow")
        agent.assert_not_called()

    async def test_invalid_breakdown_or_filter_stops_before_agent(self):
        original = self.service.call
        for field in ("inflows", "outflows", "mandatory_filters", "direction_id"):
            with self.subTest(field=field):
                async def changed(request):
                    result = await original(request)
                    if request.operation == "get_net_cash_flow" and request.arguments["period"]["start"] == "2025-02-01":
                        if field in ("inflows", "outflows"):
                            result.data[field] = "9999.99"
                        else:
                            result.sources[0][field] = {} if field == "mandatory_filters" else DIRECTION
                    return result

                with (patch.object(self.service, "call", changed),
                      patch.object(check_onec.AnalyticsAgent, "arun") as agent, self.assertRaises(ValueError)):
                    await self.run_check("--metric", "net-flow", *COMPARE)
                agent.assert_not_called()

    async def test_wrong_second_step_or_source_or_chart_is_detected(self):
        original = check_onec.AgentService.run
        for field in ("source", "step", "title", "record"):
            with self.subTest(field=field):
                async def changed(service, *args, **kwargs):
                    result = await original(service, *args, **kwargs)
                    if field == "source":
                        result.sources[1]["period"] = result.sources[0]["period"]
                    elif field == "step":
                        result.plan["steps"][1]["tool"] = "get_cash_receipts_by_direction"
                    elif field == "title":
                        result.charts[0]["title"] = "Поступления денег"
                    else:
                        result.results[1]["sources"][0]["semantic_version"] = "cash-receipts-v1"
                    return result

                with patch.object(check_onec.AgentService, "run", changed), self.assertRaises(ValueError):
                    await self.run_check("--metric", "outflows", *COMPARE, "--chart", "line")

    async def test_unsupported_parameters_rejected_before_http(self):
        for metric in ("outflows", "net-flow"):
            for extra in (("--as-of", "2025-01-01"), ("--compare-as-of", "2025-02-01"),
                          ("--by-counterparty",), ("--counterparty", "Альфа"), ("--organization", "не UUID"),
                          ("--limit", "3"), ("--compare-start", "2025-02-01"), ("--direction", " ")):
                with self.subTest(metric=metric, extra=extra), self.assertRaises(ValueError):
                    await self.run_check("--metric", metric, *extra)
        self.assertFalse(self.requests)


class CashBalanceCommandTests(LocalCommand, CashBalanceFixture):
    def upstream(self, request):
        if f"/{CASH_BALANCE}/" in request.url.path and "2025-01-01T00:00:00" in request.url.path:
            return self.balance_page(request, CASH_BALANCE, [cash_balance(1, "100.00")], self.cash_paths)
        return super().upstream(request)

    async def test_cash_balance_uses_bank_accounts_for_both_dates_and_modes(self):
        for mode in ("structured", "tools"):
            with self.subTest(mode=mode):
                options = ("--chart", "line") if mode == "structured" else ()
                report = await self.run_check(*SNAPSHOT, "--compare-as-of", "2025-01-01", "--planner-mode", mode, *options)
                self.assertEqual(report["as_of"], AS_OF)
                self.assertEqual(report["metric_id"], "cash_balance")
                result, = report["results"]
                self.assertEqual(result["sources"][0]["entity"], CASH_BALANCE)
                self.assertEqual(result["sources"][0]["dimensions"], ["Организация", "БанковскийСчет"])
                self.assertEqual([row["data"]["total"] for row in result["as_of_results"]], ["85.25", "100.00"])
                self.assertEqual(result["comparisons"][0]["delta"], "-14.75")
                if mode == "structured":
                    chart, = result["charts"]
                    self.assertEqual([point["label"] for point in chart["points"]], report["as_of_dates"])
        self.assertTrue(self.cash_paths)
        self.assertFalse(self.balance_paths + self.supplier_paths)

    async def test_one_date_does_not_require_a_grouping_or_comparison(self):
        report = await self.run_check(*SNAPSHOT)
        self.assertEqual(report["total_across_checked_organizations"], "85.25")
        self.assertEqual(report["results"][0]["comparisons"], [])
        self.assertEqual(report["results"][0]["backend_integration_status"], "completed")

    async def test_missing_register_cannot_fall_back_to_debt(self):
        self.xml = self.xml.replace(f'EntitySet Name="{CASH_BALANCE}"', 'EntitySet Name="Missing"')
        with self.assertRaises(BackendError) as caught:
            await self.run_check(*SNAPSHOT)
        self.assertEqual(caught.exception.code, "METRIC_NOT_FOUND")
        self.assertFalse(self.cash_paths + self.balance_paths + self.supplier_paths)

    async def test_mismatched_register_in_direct_response_stops_before_agent(self):
        original = self.service.call

        async def changed(request):
            result = await original(request)
            if request.operation == "get_cash_balance":
                result.sources[0]["entity"] = BALANCES
            return result

        with (patch.object(self.service, "call", changed),
              patch.object(check_onec.AnalyticsAgent, "arun") as agent, self.assertRaises(ValueError)):
            await self.run_check(*SNAPSHOT)
        agent.assert_not_called()

    async def test_incompatible_filters_and_dates_rejected_before_http(self):
        for extra in (("--direction", DIRECTION), ("--start", "2025-01-01"), ("--counterparty", "Альфа"),
                      ("--by-counterparty",), ("--chart", "line"), ("--as-of", "2025-02-29"),
                      ("--compare-as-of", "2025-02-01"), ("--compare-as-of", "2025-02-29"),
                      ("--compare-as-of", "20250101"), ("--compare-start", "2025-01-01")):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                await self.run_check(*SNAPSHOT, *extra)
        with self.assertRaises(ValueError):
            await self.run_check("--metric", "cash-balance")
        self.assertFalse(self.requests)
