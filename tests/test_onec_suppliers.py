"""Проверки независимости остатков по договорам покупателей и поставщиков."""

from dataclasses import replace
from datetime import datetime

from services.onec_data.models import (
    BALANCES, BALANCES_METRIC_ID, CATALOGS, SALES_METRIC_ID,
    SUPPLIER_BALANCES, SUPPLIER_BALANCES_METRIC_ID,
)
from services.onec_data.query import BalanceQuery
from tests.test_onec_sales import MOVEMENT_METRICS
from tests.test_onec_balances import (
    A, AS_OF, B, C, GROUPS, KEYS, ORG, OTHER, BalanceFixture, balance, balance_metadata,
)
from tools import BackendError


SUPPLIER_OPERATION = "get_supplier_balances"


class SupplierFixture(BalanceFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.entities[SUPPLIER_BALANCES] = self.entities[BALANCES]
        self.xml = balance_metadata(self.entities, (BALANCES, SUPPLIER_BALANCES))
        # Ключи совпадают с договорами покупателей, суммы специально отличаются.
        self.supplier_balances = [
            balance(1, A, "30.00"), balance(2, A, "-9.00"), balance(3, A, "1.25"),
            balance(4, B, "10.75"), balance(5, C, "-1.00"),
        ]
        self.supplier_paths = []

    def upstream(self, request):
        if f"/{SUPPLIER_BALANCES}" in request.url.path:
            return self.balance_page(request, SUPPLIER_BALANCES, self.supplier_balances, self.supplier_paths)
        return super().upstream(request)

    async def calculate_supplier(self, *, context=None, **changes):
        args = {"metric_id": SUPPLIER_BALANCES_METRIC_ID, "organization_id": ORG, "as_of": AS_OF, **changes}
        return await self.backend.call(SUPPLIER_OPERATION, args, context=context or await self.context(), timeout=10)


class SupplierTests(SupplierFixture):
    async def test_supplier_discovery_does_not_read_balances(self):
        context = await self.context()
        self.assertEqual(context.allowed_metric_ids,
                         MOVEMENT_METRICS | {SALES_METRIC_ID, BALANCES_METRIC_ID, SUPPLIER_BALANCES_METRIC_ID})
        self.assertTrue({BALANCES, SUPPLIER_BALANCES} <= context.allowed_entity_names)
        for query, expected in (("поставщикам", [SUPPLIER_BALANCES_METRIC_ID]),
                                ("задолженность перед поставщиками", [SUPPLIER_BALANCES_METRIC_ID]),
                                ("задолженность покупателей", [BALANCES_METRIC_ID]),
                                ("задолженность", [BALANCES_METRIC_ID, SUPPLIER_BALANCES_METRIC_ID])):
            found = await self.backend.call("search_metrics", {"query": query}, context=context, timeout=10)
            self.assertEqual([row["metric_id"] for row in found.data], expected)
        definition = (await self.backend.call("get_metric_definition", {"metric_id": SUPPLIER_BALANCES_METRIC_ID},
                                              context=context, timeout=10)).data
        self.assertEqual(definition["entity_name"], SUPPLIER_BALANCES)
        self.assertEqual(definition["approval"], "demo")
        self.assertEqual(definition["time_kind"], "as_of")
        self.assertEqual(definition["supported_tools"], [SUPPLIER_OPERATION])
        self.assertEqual(definition["semantic_version"], "supplier-balances-v1")
        schema = await self.backend.call("get_entity_schema", {"entity_name": SUPPLIER_BALANCES},
                                         context=context, timeout=10)
        self.assertIn("Balance", schema.data["functions"])
        self.assertEqual(self.supplier_paths + self.balance_paths, [])

    async def test_balance_search_preserves_side_across_cases_and_permissions(self):
        context = await self.context()
        for metric, register, queries in (
            (SUPPLIER_BALANCES_METRIC_ID, SUPPLIER_BALANCES,
             ("сумма кредиторской задолженности", "долг поставщика", "долг поставщикам", "кредиторке", "поставщике")),
            (BALANCES_METRIC_ID, BALANCES,
             ("сумма дебиторской задолженности", "долг покупателю", "долг клиента", "дебиторке", "покупателями")),
        ):
            denied_metric = replace(context, allowed_metric_ids=context.allowed_metric_ids - {metric})
            denied_register = replace(context, allowed_entity_names=context.allowed_entity_names - {register})
            for query in queries:
                for scope, expected in ((context, [metric]), (denied_metric, []), (denied_register, [])):
                    with self.subTest(query=query, expected=expected):
                        found = await self.backend.call("search_metrics", {"query": query}, context=scope, timeout=10)
                        self.assertEqual([row["metric_id"] for row in found.data], expected)
        self.assertEqual(self.supplier_paths + self.balance_paths, [])

    async def test_separate_supplier_balances_and_batched_names(self):
        self.supplier_balances.append(balance(6, B, "777.77", Организация_Key=OTHER))
        result = await self.calculate_supplier(group_by=GROUPS)
        self.assertTrue(result.complete)
        self.assertEqual(result.data["total"], "42.00")
        self.assertEqual({row["counterparty_id"]: (row["counterparty_name"], row["value"])
                          for row in result.data["rows"]}, {A: ("Альфа", "31.25"), B: ("Бета", "10.75")})
        self.assertEqual(result.stats["rows"], 5)
        self.assertEqual(result.stats["join_rows"], 2)
        self.assertEqual([int(page["$skip"]) for page in self.reads(SUPPLIER_BALANCES)], [0, 2, 4])
        for path, page in zip(self.supplier_paths, self.reads(SUPPLIER_BALANCES), strict=True):
            self.assertIn("Period=datetime'2025-02-01T00:00:00'", path)
            self.assertIn(f"Организация_Key eq guid''{ORG}''", path)
            self.assertIn("Dimensions='Организация,Контрагент,Договор'", path)
            self.assertEqual(page["$orderby"].split(","), KEYS)
            self.assertNotIn("$expand", page)
        predicate = self.reads(CATALOGS["counterparty"])[0]["$filter"]
        self.assertIn(A, predicate)
        self.assertIn(B, predicate)
        self.assertNotIn(C, predicate)
        source, = result.sources
        self.assertEqual(source["entity"], SUPPLIER_BALANCES)
        self.assertEqual(source["function"], "Balance")
        self.assertEqual(source["semantic_version"], "supplier-balances-v1")
        self.assertEqual(source["mandatory_filters"], {"positive_contract_balances": True})
        self.assertEqual(source["group_by"], GROUPS)
        self.assertEqual(source["joins"][0]["entity"], CATALOGS["counterparty"])
        self.assertFalse(self.balance_paths)

    async def test_identical_arguments_use_independent_cached_slices_in_either_order(self):
        context = await self.context()
        customer = (self.calculate_balance, BALANCES, "12.50")
        supplier = (self.calculate_supplier, SUPPLIER_BALANCES, "31.25")
        for date, order in ((AS_OF, (customer, supplier)), ("2025-03-01T00:00:00+03:00", (supplier, customer))):
            for cached in (False, True):
                for call, entity, total in order:
                    with self.subTest(date=date, entity=entity, cached=cached):
                        result = await call(context=context, as_of=date, counterparty_ids=[A])
                        self.assertEqual(result.data["total"], total)
                        self.assertEqual(result.sources[0]["entity"], entity)
                        self.assertEqual(result.sources[0]["counterparty_ids"], [A])
                        self.assertEqual(result.sources[0]["cache_hit"], cached)
        for paths in (self.balance_paths, self.supplier_paths):
            self.assertEqual(len(paths), 4)
            self.assertTrue(all(f"Контрагент_Key eq guid''{A}''" in path for path in paths))

    async def test_only_one_settlement_register_is_published(self):
        for entity, metric, call, forbidden, total in (
            (BALANCES, BALANCES_METRIC_ID, self.calculate_balance, SUPPLIER_BALANCES, "20.00"),
            (SUPPLIER_BALANCES, SUPPLIER_BALANCES_METRIC_ID, self.calculate_supplier, BALANCES, "42.00"),
        ):
            with self.subTest(entity=entity):
                entities = {key: value for key, value in self.entities.items() if key != forbidden}
                self.xml = balance_metadata(entities, (entity,))
                await self.service.snapshot(force_refresh=True)
                context = await self.context()
                self.assertEqual(context.allowed_metric_ids, MOVEMENT_METRICS | {SALES_METRIC_ID, metric})
                self.assertNotIn(forbidden, context.allowed_entity_names)
                missing = "кредиторской" if forbidden == SUPPLIER_BALANCES else "дебиторской"
                found = await self.backend.call("search_metrics", {"query": f"сумма {missing} задолженности"},
                                                context=context, timeout=10)
                self.assertEqual(found.data, [])
                self.assertEqual((await call(context=context)).data["total"], total)

    async def test_incomplete_or_cross_bound_schema_never_enables_suppliers(self):
        original = self.xml
        previous = await self.context()
        await self.calculate_supplier(context=previous)
        reads = len(self.supplier_paths)
        register = f"StandardODATA.{SUPPLIER_BALANCES}"
        other = f"StandardODATA.{BALANCES}"
        for old, new in (
            (f'EntitySet Name="{SUPPLIER_BALANCES}"', 'EntitySet Name="Other"'),
            (f'EntityType="{register}"', f'EntityType="{other}"'),
            (f'bindingParameter" Type="{register}"', f'bindingParameter" Type="{other}"'),
            (f'ReturnType="Collection({register}_Balance)"', f'ReturnType="Collection({other}_Balance)"'),
            (f'ComplexType Name="{SUPPLIER_BALANCES}_Balance"', 'ComplexType Name="Other"'),
            (f'ComplexType Name="{SUPPLIER_BALANCES}_Balance"><Property Name="Организация_Key" Type="Edm.Guid"',
             f'ComplexType Name="{SUPPLIER_BALANCES}_Balance"><Property Name="Организация_Key" Type="Edm.String"'),
        ):
            with self.subTest(old=old):
                self.xml = original.replace(old, new)
                self.assertNotEqual(original, self.xml)
                await self.service.snapshot(force_refresh=True)
                context = await self.context()
                self.assertEqual(context.allowed_metric_ids, MOVEMENT_METRICS | {SALES_METRIC_ID, BALANCES_METRIC_ID})
                self.assertNotIn(SUPPLIER_BALANCES, context.allowed_entity_names)
                with self.assertRaises(BackendError) as caught:
                    await self.calculate_supplier(context=previous)
                self.assertEqual(caught.exception.code, "METRIC_NOT_FOUND")
                self.assertEqual(len(self.supplier_paths), reads)

    async def test_scope_and_metric_cannot_cross_registers(self):
        context = await self.context()
        for call, wrong_metric in ((self.calculate_supplier, BALANCES_METRIC_ID),
                                   (self.calculate_balance, SUPPLIER_BALANCES_METRIC_ID)):
            with self.subTest(metric=wrong_metric), self.assertRaises(BackendError) as caught:
                await call(context=context, metric_id=wrong_metric)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENTS")
        invalid_query = BalanceQuery(metric_id=SUPPLIER_BALANCES, point=datetime(2025, 2, 1),
                                     organization_id=ORG, counterparty_ids=())
        for path in (SUPPLIER_BALANCES, SUPPLIER_BALANCES + "/Balance()", SUPPLIER_BALANCES + "_RecordType",
                     invalid_query):
            with self.subTest(path=path), self.assertRaises(BackendError) as caught:
                await self.reader.get(path)
            self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        self.assertFalse(self.supplier_paths + self.balance_paths)

        await self.calculate_supplier(context=context)
        reads = len(self.supplier_paths)
        for changes, code in (
            ({"allowed_metric_ids": frozenset({BALANCES_METRIC_ID})}, "ACCESS_DENIED"),
            ({"allowed_organization_ids": frozenset({OTHER})}, "ACCESS_DENIED"),
            ({"allowed_entity_names": context.allowed_entity_names - {SUPPLIER_BALANCES}}, "ACCESS_DENIED"),
            ({"allowed_entity_names": context.allowed_entity_names - {CATALOGS["counterparty"]}}, "ACCESS_DENIED"),
            ({"allow_demo_metrics": False}, "UNAPPROVED_METRIC"),
        ):
            with self.subTest(changes=changes), self.assertRaises(BackendError) as caught:
                await self.calculate_supplier(context=replace(context, **changes), group_by=GROUPS)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(len(self.supplier_paths), reads)
        self.assertFalse(self.balance_paths)
        self.assertFalse(self.reads(CATALOGS["counterparty"]))

    async def test_supplier_limits_include_advances_and_names_even_after_cache_hit(self):
        context = await self.context()
        for limit in (4, 6, 7, 6, 4):
            with self.subTest(limit=limit):
                bound = replace(context, remaining_rows=limit)
                if limit == 7:
                    result = await self.calculate_supplier(context=bound, group_by=GROUPS)
                    self.assertEqual(result.data["total"], "42.00")
                    self.assertEqual(result.stats["rows"] + result.stats["join_rows"], limit)
                else:
                    with self.assertRaises(BackendError) as caught:
                        await self.calculate_supplier(context=bound, group_by=GROUPS)
                    self.assertEqual(caught.exception.code, "ROW_LIMIT")

    async def test_advances_and_missing_contracts_do_not_leak_customer_amounts(self):
        self.supplier_balances = [balance(1, A, "-30.00")]
        for key, expected, count in ((A, "0.00", 1), (B, None, 0)):
            with self.subTest(key=key):
                customer = await self.calculate_balance(counterparty_ids=[key])
                self.assertIsNotNone(customer.data["total"])
                supplier = await self.calculate_supplier(counterparty_ids=[key], group_by=GROUPS)
                self.assertEqual(supplier.data["total"], expected)
                self.assertEqual(supplier.stats["rows"], count)
                self.assertEqual(supplier.data["rows"], [])
        self.assertFalse(self.reads(CATALOGS["counterparty"]))
