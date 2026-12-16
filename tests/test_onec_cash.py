"""Проверки денежных движений через HTTP-адаптер с локальной подменой OData."""

import re
from dataclasses import replace

import httpx

from services.onec_data.models import (
    CATALOGS, METRIC_ID, MOVEMENTS, NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID,
)
from tests.test_onec_data import row
from tests.test_onec_sales import DIRECTION, JANUARY, ORG, OTHER, SECOND_DIRECTION
from tests.test_onec_suppliers import SupplierFixture
from tools import BackendError


class CashFixture(SupplierFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.movements = [
            row(1, "100.00", Period="2025-01-01T00:00:00"),
            row(2, "30.00", ВидДвиженияДС="Выбытие", Period="2025-01-31T23:59:59"),
            row(3, "10.00", ВидДвиженияДС="Выбытие", НаправлениеДеятельности_Key=SECOND_DIRECTION),
            row(4, "10.00", Period="2025-02-01T00:00:00"),
            row(5, "25.00", ВидДвиженияДС="Выбытие", Period="2025-02-02T00:00:00"),
            row(6, "1000.00", Active=False),
            row(7, "2000.00", Организация_Key=OTHER),
        ]
        self.ignore_movement_filters = False

    def upstream(self, request):
        if not request.url.path.endswith("/" + MOVEMENTS):
            return super().upstream(request)
        self.assertEqual(request.method, "GET")
        params = request.url.params
        self.requests.append((MOVEMENTS, params))
        rows = self.movements
        start, size = int(params["$skip"]), int(params["$top"])
        if start == self.failed_offset:
            return httpx.Response(503)
        if not self.ignore_movement_filters:
            predicate = params["$filter"]
            if "Active eq true" in predicate:
                rows = [item for item in rows if item["Active"]]
            for field, key in re.findall(r"(\w+_Key) eq guid'([^']+)'", predicate):
                rows = [item for item in rows if item[field] == key]
            for operator, point in re.findall(r"Period (ge|lt) datetime'([^']+)'", predicate):
                rows = [item for item in rows if (item["Period"] >= point) == (operator == "ge")]
            kinds = re.findall(r"ВидДвиженияДС eq '([^']+)'", predicate)
            if kinds:
                rows = [item for item in rows if item["ВидДвиженияДС"] in kinds]
        fields = params["$select"].split(",")
        return httpx.Response(200, json={"value": [
            {key: item[key] for key in fields if key in item} for item in rows[start:start + size]
        ]})

    async def flow(self, metric=NET_FLOW_METRIC_ID, *, context=None, **changes):
        args = {"metric_id": metric, "organization_id": ORG, "period": JANUARY, **changes}
        return await self.backend.call("get_" + metric, args, context=context or await self.context(), timeout=10)


class CashFlowTests(CashFixture):
    async def test_one_pass_all_directions_filters_and_exact_breakdown(self):
        result = await self.flow()
        self.assertTrue(result.complete)
        self.assertEqual(result.data, {"total": "60.00", "inflows": "100.00", "outflows": "40.00",
                                      "rows": [{"organization_id": ORG, "value": "60.00"}], "unit": "ед. учёта"})
        self.assertEqual(result.stats["rows"], 3)
        pages = self.reads(MOVEMENTS)
        self.assertEqual([int(page["$skip"]) for page in pages], [0, 2])
        for page in pages:
            self.assertIn("Active eq true", page["$filter"])
            self.assertIn("Организация_Key eq guid'" + ORG + "'", page["$filter"])
            self.assertNotIn("НаправлениеДеятельности_Key", page["$filter"])
            self.assertNotIn("ВидДвиженияДС", page["$filter"])
            self.assertEqual(page["$orderby"], "Recorder,Recorder_Type,LineNumber")
        source, = result.sources
        self.assertIsNone(source["direction_id"])
        self.assertEqual(source["mandatory_filters"], {"active": True})
        self.assertEqual(source["period"], JANUARY)

    async def test_only_outgoing_movements_in_one_direction(self):
        result = await self.flow(OUTFLOWS_METRIC_ID, direction_id=DIRECTION)
        self.assertEqual(result.data["total"], "30.00")
        self.assertEqual(result.stats["rows"], 1)
        self.assertEqual(result.data["rows"][0]["direction_id"], DIRECTION)
        self.assertEqual(result.sources[0]["mandatory_filters"], {"active": True, "movement_kind": "Выбытие"})
        page, = self.reads(MOVEMENTS)
        self.assertIn("ВидДвиженияДС eq 'Выбытие'", page["$filter"])
        self.assertIn(f"НаправлениеДеятельности_Key eq guid'{DIRECTION}'", page["$filter"])

    async def test_zero_and_empty_are_distinct_from_one_sided_flow(self):
        outgoing = row(9, "0.30", ВидДвиженияДС="Выбытие")
        for rows, expected in (
            ([], (None, None, None)),
            ([outgoing], ("-0.30", "0.00", "0.30")),
            ([row(1, "0.10"), row(2, "0.20")], ("0.30", "0.30", "0.00")),
            ([row(1, 0.1), row(2, 0.2), outgoing], ("0.00", "0.30", "0.30")),
            ([row(1, "0.005"), row(2, "0.005"), outgoing], ("-0.29", "0.01", "0.30")),
        ):
            with self.subTest(expected=expected):
                self.movements = rows
                result = await self.flow()
                self.assertEqual(tuple(result.data[key] for key in ("total", "inflows", "outflows")), expected)
                self.assertEqual(len(result.data["rows"]), int(bool(rows)))
                self.assertEqual(result.stats["rows"], len(rows))

    async def test_unknown_movement_or_malformed_amount_cannot_generate_an_answer(self):
        for changes in ({"ВидДвиженияДС": "Возврат"}, {"ВидДвиженияДС": None}, {"Сумма": None}, {"Сумма": True},
                        {"Сумма": "NaN"}, {"Сумма": "1E+99999999"}, {"Recorder": None}, {"LineNumber": None}):
            with self.subTest(changes=changes):
                self.movements = [row(), row(2, **changes)]
                with self.assertRaises(BackendError) as error:
                    await self.flow()
                self.assertEqual(error.exception.code, "INVALID_API_RESPONSE")

    async def test_untrusted_response_must_match_all_filters_and_unique_keys(self):
        self.ignore_movement_filters = True
        item = row(1, "8.00", ВидДвиженияДС="Выбытие")
        for changes in ({"Организация_Key": OTHER}, {"Active": False}, {"НаправлениеДеятельности_Key": SECOND_DIRECTION},
                        {"Period": "2025-02-01T00:00:00"}, {"ВидДвиженияДС": "Поступление"}, {"LineNumber": 1}):
            with self.subTest(changes=changes):
                self.movements = [item, {**item, "LineNumber": 2}, {**item, "LineNumber": 3, **changes}]
                with self.assertRaises(BackendError) as error:
                    await self.flow(OUTFLOWS_METRIC_ID, direction_id=DIRECTION)
                self.assertEqual(error.exception.code, "INVALID_API_RESPONSE")

    async def test_limit_or_error_on_second_page_never_returns_partial_total(self):
        context = await self.context()
        with self.assertRaises(BackendError) as error:
            await self.flow(context=replace(context, remaining_rows=2))
        self.assertEqual(error.exception.code, "ROW_LIMIT")
        self.failed_offset = 2
        with self.assertRaises(BackendError) as error:
            await self.flow()
        self.assertEqual(error.exception.code, "ODATA_ERROR")

    async def test_permissions_and_unsupported_filters_are_enforced_before_movements(self):
        context = await self.context()
        for changes, args, expected in (
            ({"allow_demo_metrics": False}, {}, "UNAPPROVED_METRIC"),
            ({"allowed_metric_ids": frozenset({METRIC_ID})}, {}, "ACCESS_DENIED"),
            ({"allowed_entity_names": context.allowed_entity_names - {MOVEMENTS}}, {}, "ACCESS_DENIED"),
            ({"allowed_entity_names": context.allowed_entity_names - {CATALOGS["direction"]}},
             {"direction_id": DIRECTION}, "ACCESS_DENIED"),
            ({}, {"organization_id": OTHER}, "ACCESS_DENIED"),
            ({}, {"direction_id": OTHER}, "ACCESS_DENIED"),
            ({}, {"direction_id": "не UUID"}, "INVALID_ARGUMENTS"),
            ({}, {"filters": {"active": False}}, "INVALID_ARGUMENTS"),
            ({}, {"period": {"start": "2024-01-01", "end_exclusive": "2025-01-02"}}, "INVALID_ARGUMENTS"),
        ):
            with self.subTest(args=args, expected=expected):
                with self.assertRaises(BackendError) as error:
                    await self.flow(context=replace(context, **changes), **args)
                self.assertEqual(error.exception.code, expected)
        self.assertEqual(self.reads(MOVEMENTS), [])

    async def test_search_distinguishes_cash_metrics_even_if_one_is_unavailable(self):
        context = await self.context()
        for text, expected in (("чистый денежный поток", NET_FLOW_METRIC_ID),
                               ("сумма выбытий денег", OUTFLOWS_METRIC_ID),
                               ("расходы денежных средств", OUTFLOWS_METRIC_ID),
                               ("поступления по направлению", METRIC_ID),
                               ("сколько денег осталось", None)):
            for scope in (context, replace(context, allowed_metric_ids=context.allowed_metric_ids - {expected})):
                with self.subTest(query=text, available=expected in scope.allowed_metric_ids):
                    result = await self.backend.call("search_metrics", {"query": text}, context=scope, timeout=10)
                    ids = [expected] if expected in scope.allowed_metric_ids else []
                    self.assertEqual([item["metric_id"] for item in result.data], ids)
        self.assertEqual(self.reads(MOVEMENTS), [])

    async def test_net_flow_expression_never_falls_back_to_its_components(self):
        context = await self.context()
        denied_metric = replace(context, allowed_metric_ids=context.allowed_metric_ids - {NET_FLOW_METRIC_ID})
        denied_register = replace(context, allowed_entity_names=context.allowed_entity_names - {MOVEMENTS})
        for text in ("поступления минус выбытия", "поступления минус расходы",
                     "Поступления   МИНУС выплаты за январь", "сумма поступлений минус сумма выбытий"):
            for scope, expected in ((context, [NET_FLOW_METRIC_ID]), (denied_metric, []), (denied_register, [])):
                with self.subTest(query=text, expected=expected):
                    result = await self.backend.call("search_metrics", {"query": text}, context=scope, timeout=10)
                    self.assertTrue(result.complete)
                    self.assertEqual([item["metric_id"] for item in result.data], expected)
        self.service.enable_flows = False
        result = await self.backend.call("search_metrics", {"query": "поступления минус расходы"},
                                         context=context, timeout=10)
        self.assertEqual(result.data, [])
        self.assertEqual(self.reads(MOVEMENTS), [])

    async def test_search_requires_correct_order_of_net_flow_operands(self):
        context = await self.context()
        for text in ("расходы минус поступления", "поступления и выбытия"):
            with self.subTest(query=text):
                result = await self.backend.call("search_metrics", {"query": text}, context=context, timeout=10)
                self.assertEqual({item["metric_id"] for item in result.data}, {METRIC_ID, OUTFLOWS_METRIC_ID})
        self.assertEqual(self.reads(MOVEMENTS), [])
