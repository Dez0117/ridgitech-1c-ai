"""Проверки остатков денег с подменой виртуальной таблицы по банковским счетам."""

import asyncio
from dataclasses import replace
from unittest.mock import patch
from uuid import UUID

from services.onec_data.cash_balance import read_cash_balance
from services.onec_data.models import (
    BALANCES, CASH_BALANCE, CASH_BALANCE_METRIC_ID, CATALOGS, SUPPLIER_BALANCES,
)
from tests.test_onec_suppliers import AS_OF, ORG, OTHER, SupplierFixture, balance_metadata
from tools import BackendError


OPERATION = "get_cash_balance"
CASH_KEYS = ["Организация_Key", "БанковскийСчет_Key"]


def cash_balance(account, amount, **changes):
    return {"Организация_Key": ORG, "БанковскийСчет_Key": str(UUID(int=account)), "СуммаBalance": amount, **changes}


def cash_metadata(entities):
    xml = balance_metadata(entities, (BALANCES, SUPPLIER_BALANCES, CASH_BALANCE))
    contract_fields = '<Property Name="Контрагент_Key" Type="Edm.Guid"/><Property Name="Договор_Key" Type="Edm.Guid"/>'
    header = f'<ComplexType Name="{CASH_BALANCE}_Balance"><Property Name="Организация_Key" Type="Edm.Guid"/>'
    return xml.replace(header + contract_fields, header + '<Property Name="БанковскийСчет_Key" Type="Edm.Guid"/>')


class CashBalanceFixture(SupplierFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.entities[CASH_BALANCE] = self.entities[BALANCES]
        self.xml = cash_metadata(self.entities)
        self.cash_balances = [cash_balance(1, "100.00"), cash_balance(2, "-15.25"), cash_balance(3, "0.50")]
        self.cash_paths = []

    def upstream(self, request):
        if f"/{CASH_BALANCE}/" in request.url.path:
            return self.balance_page(request, CASH_BALANCE, self.cash_balances, self.cash_paths)
        return super().upstream(request)

    async def calculate_cash(self, *, context=None, **changes):
        args = {"metric_id": CASH_BALANCE_METRIC_ID, "organization_id": ORG, "as_of": AS_OF, **changes}
        return await self.backend.call(OPERATION, args, context=context or await self.context(), timeout=10)


class CashBalanceTests(CashBalanceFixture):
    async def test_declared_function_is_independent_of_counterparties(self):
        del self.entities[CATALOGS["counterparty"]]
        self.xml = cash_metadata(self.entities)
        context = await self.context()
        self.assertIn(CASH_BALANCE_METRIC_ID, context.allowed_metric_ids)
        self.assertIn(CASH_BALANCE, context.allowed_entity_names)
        self.assertNotIn(BALANCES, context.allowed_entity_names)
        definition = await self.backend.call("get_metric_definition", {"metric_id": CASH_BALANCE_METRIC_ID},
                                             context=context, timeout=10)
        self.assertEqual(definition.data["supported_tools"], [OPERATION])
        self.assertEqual(definition.data["approval"], "demo")
        self.assertEqual(definition.data["time_kind"], "as_of")
        schema = await self.backend.call("get_entity_schema", {"entity_name": CASH_BALANCE}, context=context, timeout=10)
        self.assertEqual(schema.data["functions"], ["Balance"])
        self.assertEqual(set(schema.data["query_plan_schema"]["properties"]), {"organization_id", "metric_id", "as_of"})
        self.assertFalse(self.cash_paths)
        self.assertEqual((await self.calculate_cash(context=context)).data["total"], "85.25")
        self.assertFalse(self.reads(CATALOGS["counterparty"]))

    async def test_unavailable_or_mismatched_function_blocks_only_cash_balance(self):
        original = self.xml
        previous = await self.context()
        await self.calculate_cash(context=previous)
        reads = len(self.cash_paths)
        for old, new in (
            (f'EntitySet Name="{CASH_BALANCE}"', 'EntitySet Name="Other"'),
            (f'bindingParameter" Type="StandardODATA.{CASH_BALANCE}"', 'bindingParameter" Type="StandardODATA.Other"'),
            (f'Collection(StandardODATA.{CASH_BALANCE}_Balance)', f'Collection(StandardODATA.{BALANCES}_Balance)'),
            ('БанковскийСчет_Key" Type="Edm.Guid"', 'БанковскийСчет_Key" Type="Edm.String"'),
            ('БанковскийСчет_Key" Type="Edm.Guid"', 'Договор_Key" Type="Edm.Guid"'),
            ('БанковскийСчет_Key" Type="Edm.Guid"/>', 'БанковскийСчет_Key" Type="Edm.Guid"/><Property Name="X" Type="Edm.Guid"/>'),
        ):
            with self.subTest(old=old):
                self.xml = original.replace(old, new)
                self.assertNotEqual(original, self.xml)
                await self.service.snapshot(force_refresh=True)
                context = await self.context()
                self.assertNotIn(CASH_BALANCE_METRIC_ID, context.allowed_metric_ids)
                self.assertNotIn(CASH_BALANCE, context.allowed_entity_names)
                self.assertIn(BALANCES, context.allowed_entity_names)
                with self.assertRaises(BackendError) as caught:
                    await self.calculate_cash(context=previous)
                self.assertEqual(caught.exception.code, "METRIC_NOT_FOUND")
                self.assertEqual(len(self.cash_paths), reads)

    async def test_account_balances_are_signed_and_isolated_from_debt(self):
        self.cash_balances.append(cash_balance(4, "777.77", Организация_Key=OTHER))
        result = await self.calculate_cash()
        self.assertTrue(result.complete)
        self.assertEqual(result.data, {"total": "85.25", "unit": "ед. учёта",
                                       "rows": [{"organization_id": ORG, "value": "85.25"}]})
        self.assertEqual(result.stats["rows"], 3)
        self.assertEqual(result.stats["pages"], 2)
        source, = result.sources
        self.assertEqual(source["entity"], CASH_BALANCE)
        self.assertEqual(source["function"], "Balance")
        self.assertEqual(source["semantic_version"], "cash-balance-v1")
        self.assertEqual(source["as_of"], AS_OF)
        self.assertEqual(source["organization_id"], ORG)
        self.assertEqual(source["timezone"], "Europe/Moscow")
        self.assertEqual(source["mandatory_filters"], {})
        self.assertEqual(source["dimensions"], ["Организация", "БанковскийСчет"])
        self.assertFalse(self.balance_paths + self.supplier_paths)
        self.assertEqual([int(page["$skip"]) for page in self.reads(CASH_BALANCE)], [0, 2])
        for path, page in zip(self.cash_paths, self.reads(CASH_BALANCE), strict=True):
            self.assertIn("Period=datetime'2025-02-01T00:00:00'", path)
            self.assertIn(f"Организация_Key eq guid''{ORG}''", path)
            self.assertIn("Dimensions='Организация,БанковскийСчет'", path)
            self.assertEqual(page["$orderby"].split(","), CASH_KEYS)
            self.assertEqual(page["$select"].split(","), CASH_KEYS + ["СуммаBalance"])
            self.assertNotIn("$expand", page)
        self.assertEqual((await self.calculate_supplier()).data["total"], "42.00")
        self.assertEqual((await self.calculate_balance()).data["total"], "20.00")
        cached = await self.calculate_cash()
        self.assertTrue(cached.sources[0]["cache_hit"])
        self.assertEqual(cached.data, result.data)

    async def test_empty_zero_negative_and_rounded_totals(self):
        self.reader.settings.onec_balance_ttl_seconds = 0
        for amounts, total in (([], None), (["5.20", "-5.20"], "0.00"), (["-10.00"], "-10.00"),
                               (["0.004", "0.001"], "0.01"), (["-0.001"], "0.00")):
            with self.subTest(amounts=amounts):
                self.cash_balances = [cash_balance(i, amount) for i, amount in enumerate(amounts, 1)]
                result = await self.calculate_cash()
                self.assertEqual(result.data["total"], total)
                self.assertEqual(len(result.data["rows"]), int(bool(amounts)))
                self.assertEqual(result.stats["rows"], len(amounts))
                if not amounts:
                    self.assertTrue(any("не подтверждает нулевой итог" in warning for warning in result.warnings))

    async def test_large_signed_values_are_summed_before_rounding(self):
        amount = "9" * 28 + ".99"
        self.cash_balances = [cash_balance(1, "-" + amount), cash_balance(2, "-" + amount),
                              cash_balance(3, "0.015"), cash_balance(4, amount)]
        result = await self.calculate_cash()
        self.assertEqual(result.data["total"], "-" + "9" * 28 + ".98")

    async def test_unsupported_parameters_and_raw_paths_are_rejected(self):
        context = await self.context()
        for changes in ({"as_of": "2025-02-01T00:00:00"}, {"as_of": "2025-02-01T00:00:00Z"},
                        {"as_of": "2025-02-01T12:00:00+03:00"}, {"counterparty_ids": []},
                        {"direction_id": OTHER}, {"bank_account_id": OTHER}, {"group_by": []},
                        {"metric_id": "supplier_balances"}):
            with self.subTest(changes=changes), self.assertRaises(BackendError) as caught:
                await self.calculate_cash(context=context, **changes)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENTS")
        for path in (CASH_BALANCE, CASH_BALANCE + "/Balance()", CASH_BALANCE + "_RecordType"):
            with self.subTest(path=path), self.assertRaises(BackendError) as caught:
                await self.reader.get(path)
            self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        self.assertFalse(self.cash_paths)

    async def test_permissions_and_budget_apply_before_and_after_caching(self):
        context = await self.context()
        with self.assertRaises(BackendError) as caught:
            await self.calculate_cash(context=replace(context, remaining_rows=2))
        self.assertEqual(caught.exception.code, "ROW_LIMIT")
        result = await self.calculate_cash(context=replace(context, remaining_rows=3))
        self.assertEqual(result.data["total"], "85.25")
        reads = len(self.cash_paths)
        for changes, code in (
            ({"remaining_rows": 2}, "ROW_LIMIT"),
            ({"allowed_metric_ids": context.allowed_metric_ids - {CASH_BALANCE_METRIC_ID}}, "ACCESS_DENIED"),
            ({"allowed_organization_ids": frozenset({OTHER})}, "ACCESS_DENIED"),
            ({"allowed_entity_names": context.allowed_entity_names - {CASH_BALANCE}}, "ACCESS_DENIED"),
            ({"allow_demo_metrics": False}, "UNAPPROVED_METRIC"),
        ):
            with self.subTest(changes=changes), self.assertRaises(BackendError) as caught:
                await self.calculate_cash(context=replace(context, **changes))
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(len(self.cash_paths), reads)

    async def test_wrong_organization_repeated_account_and_invalid_amount_are_not_cached(self):
        self.ignore_balance_filters = True
        context = await self.context()
        for changes in ({"Организация_Key": OTHER}, {"БанковскийСчет_Key": "не UUID"},
                        {"БанковскийСчет_Key": str(UUID(int=1)).replace("-", "")},
                        {"СуммаBalance": "NaN"}, {"СуммаBalance": "1e29"}, {"СуммаBalance": True},
                        {"СуммаBalance": "-1e999999999"}, {"СуммаBalance": "1e-29"},
                        {"СуммаBalance": None}):
            self.cash_balances[-1] = cash_balance(3, "0.50", **changes)
            with self.subTest(changes=changes), self.assertRaises(BackendError) as caught:
                await self.calculate_cash(context=context)
            self.assertEqual(caught.exception.code, "INVALID_API_RESPONSE")
        self.cash_balances[-1] = cash_balance(3, "0.50")
        self.failed_offset = 2
        with self.assertRaises(BackendError) as caught:
            await self.calculate_cash(context=context)
        self.assertEqual(caught.exception.code, "ODATA_ERROR")
        self.failed_offset = None
        self.assertEqual((await self.calculate_cash(context=context)).data["total"], "85.25")

    async def test_refresh_prevents_old_cash_slice_from_overwriting_new_data(self):
        context = await self.context()
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed_read(*args):
            result = await read_cash_balance(*args)
            if not started.is_set():
                started.set()
                await release.wait()
            return result

        with patch("services.onec_data.cash_balance.read_cash_balance", delayed_read):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                pending = tasks.create_task(self.calculate_cash(context=context))
                await started.wait()
                self.cash_balances[0]["СуммаBalance"] = "110.00"
                await self.service.snapshot(force_refresh=True)
                fresh = await self.calculate_cash(context=context)
                release.set()
        self.assertEqual(pending.result().data["total"], "85.25")
        self.assertEqual(fresh.data["total"], "95.25")
        cached = await self.calculate_cash(context=context)
        self.assertTrue(cached.sources[0]["cache_hit"])
        self.assertEqual(cached.data, fresh.data)
