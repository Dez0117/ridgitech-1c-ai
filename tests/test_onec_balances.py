"""Проверка остатков покупателей через HTTP-адаптер и локальную виртуальную таблицу 1С."""

import asyncio
import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

import httpx

from agent.onec_snapshot import OneCSnapshotBackend
from services.onec_data.balances import read_balances
from services.onec_data.metadata_state import schema_diff
from services.onec_data.models import BALANCES, BALANCES_METRIC_ID, CATALOGS, METRIC_ID, SALES_METRIC_ID
from tests.test_onec_sales import A, B, C, MOVEMENT_METRICS, ORG, OTHER, SalesFixture, metadata
from tools import BackendError


AS_OF = "2025-02-01T00:00:00+03:00"
OPERATION = "get_customer_balances"
KEYS = ["Организация_Key", "Контрагент_Key", "Договор_Key"]
GROUPS = ["counterparty_id"]


def balance(contract, customer, amount, **changes):
    return {"Организация_Key": ORG, "Контрагент_Key": customer, "Договор_Key": str(UUID(int=contract)),
            "СуммаBalance": amount, **changes}


def balance_metadata(entities, registers=(BALANCES,)):
    xml = metadata(entities).decode().replace("<Schema ", '<Schema Namespace="StandardODATA" ')
    for register in registers:
        xml = add_balance_function(xml, register)
    return xml


def add_balance_function(xml, register):
    fields = "".join(f'<Property Name="{key}" Type="Edm.Guid"/>' for key in KEYS)
    row = (f'<ComplexType Name="{register}_Balance">{fields}'
           '<Property Name="СуммаBalance" Type="Edm.Double"/></ComplexType>')
    function = (
        '<FunctionImport Name="Balance" IsBindable="true" IsSideEffecting="false" '
        f'ReturnType="Collection(StandardODATA.{register}_Balance)">'
        f'<Parameter Name="bindingParameter" Type="StandardODATA.{register}"/>'
        '<Parameter Name="Condition" Type="Edm.String"/><Parameter Name="Dimensions" Type="Edm.String"/>'
        '<Parameter Name="Period" Type="Edm.DateTime"/></FunctionImport>'
    )
    return xml.replace("<EntityContainer>", row + "<EntityContainer>").replace("</EntityContainer>", function + "</EntityContainer>")


class BalanceFixture(SalesFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.reader.settings.onec_balance_ttl_seconds = 60
        self.entities[BALANCES] = (["Recorder", "Recorder_Type"], {"Recorder": "String", "Recorder_Type": "String"})
        self.xml = balance_metadata(self.entities)
        self.balances = [balance(1, A, "10.00"), balance(2, A, "-3.00"), balance(3, A, "2.50"),
                         balance(4, B, "7.50"), balance(5, C, "-1.00")]
        self.balance_paths = []
        self.ignore_balance_filters = False
        self.failed_offset = None

    def upstream(self, request):
        path, params = request.url.path, request.url.params
        self.assertEqual(request.method, "GET")
        if path.endswith("/$metadata"):
            self.requests.append(("$metadata", params))
            return httpx.Response(200, content=self.xml.encode(), headers={"DataServiceVersion": "3.0"})
        if f"/{BALANCES}" not in path:
            return super().upstream(request)
        return self.balance_page(request, BALANCES, self.balances, self.balance_paths)

    def balance_page(self, request, register, rows, paths):
        path, params = request.url.path, request.url.params
        self.assertEqual(request.method, "GET")
        self.assertIn(f"/{register}/Balance(", path)
        paths.append(path)
        self.requests.append((register, params))
        offset, size = int(params["$skip"]), int(params["$top"])
        if offset == self.failed_offset:
            return httpx.Response(503)
        if not self.ignore_balance_filters:
            predicate = path.replace("''", "'") + " " + params.get("$filter", "")
            for key in ("Организация_Key", "Контрагент_Key"):
                allowed = re.findall(rf"{key} eq guid'([^']+)'", predicate)
                if allowed:
                    rows = [row for row in rows if row[key] in allowed]
        fields = params["$select"].split(",")
        return httpx.Response(200, json={"value": [
            {key: row[key] for key in fields if key in row} for row in rows[offset:offset + size]
        ]})

    async def calculate_balance(self, *, context=None, **changes):
        args = {"metric_id": BALANCES_METRIC_ID, "organization_id": ORG, "as_of": AS_OF, **changes}
        return await self.backend.call(OPERATION, args, context=context or await self.context(), timeout=10)


class BalanceTests(BalanceFixture):
    async def test_only_published_balance_can_be_discovered_without_reading_contracts(self):
        context = await self.context()
        self.assertEqual(context.allowed_metric_ids, MOVEMENT_METRICS | {SALES_METRIC_ID, BALANCES_METRIC_ID})
        self.assertIn(BALANCES, context.allowed_entity_names)
        found = await self.backend.call("search_metrics", {"query": "задолженность"}, context=context, timeout=10)
        self.assertIn(BALANCES_METRIC_ID, {definition["metric_id"] for definition in found.data})
        definition = (await self.backend.call("get_metric_definition", {"metric_id": BALANCES_METRIC_ID},
                                              context=context, timeout=10)).data
        self.assertEqual(definition["entity_name"], BALANCES)
        self.assertEqual(definition["approval"], "demo")
        self.assertEqual(definition["time_kind"], "as_of")
        self.assertEqual(definition["allowed_group_by"], GROUPS)
        self.assertEqual(definition["supported_tools"], [OPERATION])
        schema = await self.backend.call("get_entity_schema", {"entity_name": BALANCES}, context=context, timeout=10)
        self.assertIn("Balance", schema.data["functions"])
        self.assertEqual(self.balance_paths, [])
        self.assertEqual(self.reads(CATALOGS["counterparty"]), [])

    async def test_broken_balance_publication_leaves_receipts_and_sales_available(self):
        original = self.xml
        for token, replacement in (
            (f'EntitySet Name="{BALANCES}"', 'EntitySet Name="Other"'),
            ('FunctionImport Name="Balance"', 'FunctionImport Name="Turnovers"'),
            ('IsSideEffecting="false"', 'IsSideEffecting="true"'),
            (f'bindingParameter" Type="StandardODATA.{BALANCES}"', 'bindingParameter" Type="StandardODATA.Other"'),
            (f'ReturnType="Collection(StandardODATA.{BALANCES}_Balance)"', 'ReturnType="Collection(StandardODATA.Other)"'),
            ('Parameter Name="Period" Type="Edm.DateTime"', 'Parameter Name="Period" Type="Edm.String"'),
            ('СуммаBalance" Type="Edm.Double"', 'СуммаBalance" Type="Edm.String"'),
            ('Договор_Key" Type="Edm.Guid"', 'Договор_Key" Type="Edm.String"'),
        ):
            with self.subTest(token=token):
                self.xml = original.replace(token, replacement)
                self.assertNotEqual(self.xml, original)
                await self.service.snapshot(force_refresh=True)
                context = await self.context()
                self.assertEqual(context.allowed_metric_ids, MOVEMENT_METRICS | {SALES_METRIC_ID})
                self.assertNotIn(BALANCES, context.allowed_entity_names)
        self.assertEqual(self.balance_paths, [])

    async def test_cash_snapshot_with_complete_metadata_cannot_return_balances(self):
        xml = self.xml.encode()
        snapshot = {"base_id": "archive", "metadata_sha256": hashlib.sha256(xml).hexdigest(),
                    "dimensions": {"organization": [{"id": ORG, "name": "Организация"}],
                                   "direction": []}, "periods": [], "records": []}
        with TemporaryDirectory() as folder:
            (Path(folder) / "snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
            (Path(folder) / "metadata.xml").write_bytes(xml)
            archive = OneCSnapshotBackend(folder)
            try:
                context = await archive.context("archive", allow_demo_metrics=True)
                self.assertNotIn(BALANCES_METRIC_ID, context.allowed_metric_ids)
                self.assertNotIn(BALANCES, context.allowed_entity_names)
            finally:
                await archive.close()

    async def test_refresh_removing_balance_prevents_reuse_of_an_earlier_slice(self):
        context = await self.context()
        await self.calculate_balance(context=context)
        previous = self.service.observed_metadata["schema"]
        original = self.xml
        self.xml = original.replace('FunctionImport Name="Balance"', 'FunctionImport Name="Turnovers"')
        await self.service.snapshot(force_refresh=True)
        delta = schema_diff(previous, self.service.observed_metadata["schema"])["entities_changed"][BALANCES]
        self.assertEqual(delta["functions_changed"]["before"], ["Balance"])
        self.assertIn("balance_fields_changed", delta)
        self.assertEqual((await self.context()).allowed_metric_ids, MOVEMENT_METRICS | {SALES_METRIC_ID})
        with self.assertRaises(BackendError) as caught:
            await self.calculate_balance(context=context)
        self.assertEqual(caught.exception.code, "METRIC_NOT_FOUND")
        self.xml = original
        await self.service.snapshot(force_refresh=True)
        self.assertIn(BALANCES_METRIC_ID, (await self.context()).allowed_metric_ids)

    async def test_positive_contract_balances_are_not_offset_by_advances(self):
        self.balances.append(balance(6, A, "999.00", Организация_Key=OTHER))
        result = await self.calculate_balance()
        self.assertTrue(result.complete)
        self.assertEqual(result.data["total"], "20.00")
        self.assertEqual(result.data["unit"], "ед. учёта")
        self.assertEqual([row["value"] for row in result.data["rows"]], ["20.00"])
        self.assertEqual(result.stats["rows"], 5)
        self.assertEqual(result.stats["pages"], 3)
        self.assertEqual(self.reads(CATALOGS["counterparty"]), [])
        self.assertEqual([int(page["$skip"]) for page in self.reads(BALANCES)], [0, 2, 4])
        for path, page in zip(self.balance_paths, self.reads(BALANCES), strict=True):
            self.assertIn("Period=datetime'2025-02-01T00:00:00'", path)
            self.assertIn("Dimensions='Организация,Контрагент,Договор'", path)
            self.assertIn(f"Организация_Key eq guid''{ORG}''", path)
            self.assertEqual(page["$orderby"].split(","), KEYS)
            self.assertEqual(set(page["$select"].split(",")), {*KEYS, "СуммаBalance"})
            self.assertNotIn("$expand", page)
        source = result.sources[0]
        self.assertEqual(source["entity"], BALANCES)
        self.assertEqual(source["function"], "Balance")
        self.assertEqual(source["as_of"], AS_OF)
        self.assertEqual(source["organization_id"], ORG)
        self.assertEqual(source["group_by"], [])
        self.assertEqual(source["counterparty_ids"], [])

    async def test_customer_filter_and_batch_join_use_only_selected_debtors(self):
        result = await self.calculate_balance(counterparty_ids=[A, C], group_by=GROUPS)
        self.assertEqual(result.data["total"], "12.50")
        self.assertEqual(result.stats["rows"], 4)
        self.assertEqual(result.stats["join_rows"], 1)
        self.assertEqual(result.data["rows"][0]["counterparty_name"], "Альфа")
        self.assertEqual([row["counterparty_id"] for row in result.data["rows"]], [A])
        self.assertEqual(result.sources[0]["group_by"], GROUPS)
        self.assertEqual(result.sources[0]["counterparty_ids"], [A, C])
        for path, params in zip(self.balance_paths, self.reads(BALANCES), strict=True):
            condition = path.replace("''", "'") + params.get("$filter", "")
            self.assertEqual(set(re.findall(r"Контрагент_Key eq guid'([^']+)'", condition)), {A, C})
        predicates = [params["$filter"] for params in self.reads(CATALOGS["counterparty"])]
        self.assertTrue(predicates)
        self.assertTrue(all(re.findall(r"Ref_Key eq guid'([^']+)'", item) == [A] for item in predicates))

    async def test_no_contracts_is_distinct_from_no_positive_contracts(self):
        self.balances = []
        empty = await self.calculate_balance(group_by=GROUPS)
        self.assertIsNone(empty.data["total"])
        self.assertEqual(empty.data["rows"], [])
        self.balances = [balance(1, C, "-10.00"), balance(2, A, "0.00")]
        result = await self.calculate_balance(as_of="2025-02-02T00:00:00+03:00", group_by=GROUPS)
        self.assertEqual(result.data["total"], "0.00")
        self.assertEqual(result.data["rows"], [])
        self.assertEqual(result.stats["rows"], 2)
        self.assertEqual(self.reads(CATALOGS["counterparty"]), [])

    async def test_large_customer_selection_batches_both_the_filter_and_the_join(self):
        self.reader.settings.odata_page_size = 100
        customers = [str(UUID(int=n)) for n in range(20, 53)]
        self.catalogs[CATALOGS["counterparty"]] = {key: f"Покупатель {n}" for n, key in enumerate(customers)}
        self.balances = [balance(n, key, "0.10") for n, key in enumerate(customers, 1)]
        self.balances.append(balance(100, A, "999"))
        context = await self.context()
        with self.assertRaises(BackendError) as caught:
            await self.calculate_balance(context=replace(context, remaining_rows=32), counterparty_ids=customers)
        self.assertEqual(caught.exception.code, "ROW_LIMIT")
        self.balance_paths.clear()
        result = await self.calculate_balance(context=context, counterparty_ids=customers, group_by=GROUPS)
        self.assertEqual(result.data["total"], "3.30")
        self.assertEqual(result.stats["rows"], 33)
        self.assertEqual(result.stats["join_rows"], 33)
        self.assertEqual({row["counterparty_id"] for row in result.data["rows"]}, set(customers))
        filters = [re.findall(r"Контрагент_Key eq guid''([^']+)''", path) for path in self.balance_paths]
        joins = [re.findall(r"Ref_Key eq guid'([^']+)'", page["$filter"]) for page in self.reads(CATALOGS["counterparty"])]
        for batches in (filters, joins):
            self.assertEqual(sorted(len(batch) for batch in batches), [1, 16, 16])
            self.assertCountEqual([key for batch in batches for key in batch], customers)

    async def test_invalid_key_amount_or_duplicate_contract_on_last_page_rejects_all_rows(self):
        self.ignore_balance_filters = True
        context = await self.context()
        for changes in ({"Организация_Key": OTHER}, {"Контрагент_Key": None}, {"Договор_Key": "нет UUID"},
                        {"СуммаBalance": "NaN"}, {"СуммаBalance": True}, {"СуммаBalance": None},
                        {"СуммаBalance": "1e28"}, {"СуммаBalance": "-Infinity"}, {"СуммаBalance": "не число"},
                        {"Контрагент_Key": A, "Договор_Key": self.balances[0]["Договор_Key"].replace("-", "")}):
            with self.subTest(changes=changes):
                self.balances[-1] = {**balance(5, C, "1.00"), **changes}
                with self.assertRaises(BackendError) as caught:
                    await self.calculate_balance(context=context)
                self.assertEqual(caught.exception.code, "INVALID_API_RESPONSE")
        with self.assertRaises(BackendError) as caught:
            await self.calculate_balance(context=context, counterparty_ids=[B])
        self.assertEqual(caught.exception.code, "INVALID_API_RESPONSE")

    async def test_unsupported_parameters_and_raw_paths_never_reach_odata(self):
        context = await self.context()
        for changes in ({"as_of": "2025-02-01T00:00:00"}, {"as_of": "2025-02-01T12:00:00+03:00"},
                        {"counterparty_ids": [A, A]}, {"counterparty_ids": ["не UUID"]},
                        {"group_by": ["direction_id"]}, {"group_by": GROUPS * 2},
                        {"metric_id": SALES_METRIC_ID}, {"filters": {"active": False}}):
            with self.subTest(changes=changes), self.assertRaises(BackendError) as caught:
                await self.calculate_balance(context=context, **changes)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENTS")
        for path in (BALANCES, BALANCES + "/Balance()", BALANCES + "_RecordType"):
            with self.subTest(path=path), self.assertRaises(BackendError) as caught:
                await self.reader.get(path)
            self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        self.assertEqual(self.balance_paths, [])

    async def test_acl_and_demo_approval_are_checked_even_after_a_cache_hit(self):
        context = await self.context()
        result = await self.calculate_balance(context=context, group_by=GROUPS)
        self.assertEqual(result.stats["join_rows"], 2)
        self.assertEqual({row["counterparty_id"]: row["value"] for row in result.data["rows"]},
                         {A: "12.50", B: "7.50"})
        reads = len(self.balance_paths)
        for changes, code in (
            ({"allowed_metric_ids": frozenset({METRIC_ID})}, "ACCESS_DENIED"),
            ({"allowed_organization_ids": frozenset({OTHER})}, "ACCESS_DENIED"),
            ({"allowed_entity_names": context.allowed_entity_names - {BALANCES}}, "ACCESS_DENIED"),
            ({"allowed_entity_names": context.allowed_entity_names - {CATALOGS["counterparty"]}}, "ACCESS_DENIED"),
            ({"allow_demo_metrics": False}, "UNAPPROVED_METRIC"),
        ):
            with self.subTest(changes=changes), self.assertRaises(BackendError) as caught:
                await self.calculate_balance(context=replace(context, **changes), group_by=GROUPS)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(len(self.balance_paths), reads)

    async def test_budget_counts_all_contracts_and_joined_names_including_cached_rows(self):
        context = await self.context()
        for remaining in (4, 5, 6, 7, 6, 4):
            with self.subTest(remaining=remaining):
                bounded = replace(context, remaining_rows=remaining)
                if remaining == 7:
                    result = await self.calculate_balance(context=bounded, group_by=GROUPS)
                    self.assertEqual(result.stats["rows"] + result.stats["join_rows"], 7)
                    self.assertEqual(result.data["total"], "20.00")
                else:
                    with self.assertRaises(BackendError) as caught:
                        await self.calculate_balance(context=bounded, group_by=GROUPS)
                    self.assertEqual(caught.exception.code, "ROW_LIMIT")

    async def test_failed_page_is_not_cached_and_retry_starts_at_first_contract(self):
        self.failed_offset = 2
        with self.assertRaises(BackendError) as caught:
            await self.calculate_balance()
        self.assertEqual(caught.exception.code, "ODATA_ERROR")
        self.failed_offset = None
        result = await self.calculate_balance()
        self.assertEqual(result.data["total"], "20.00")
        self.assertEqual([int(page["$skip"]) for page in self.reads(BALANCES)], [0, 2, 0, 2, 4])

    async def test_inconsistent_rounding_is_not_cached(self):
        self.balances = [balance(1, A, "1.004"), balance(2, B, "2.004")]
        with self.assertRaises(BackendError) as caught:
            await self.calculate_balance()
        self.assertEqual(caught.exception.code, "INVALID_API_RESPONSE")
        self.balances[0]["СуммаBalance"] = "1.00"
        result = await self.calculate_balance()
        self.assertEqual(result.data["total"], "3.00")
        self.assertFalse(result.sources[0]["cache_hit"])

    async def test_cache_is_scoped_to_organization_date_customers_and_catalog_version(self):
        self.reader.settings.odata_page_size = 100
        self.catalogs[CATALOGS["organization"]][OTHER] = "Другая организация"
        self.balances.append(balance(6, A, "100.00", Организация_Key=OTHER))
        first = await self.calculate_balance()
        self.balances[0]["СуммаBalance"] = "11.00"
        cached = await self.calculate_balance()
        self.assertEqual(first.data, cached.data)
        self.assertEqual(len(self.balance_paths), 1)
        self.assertEqual((await self.calculate_balance(organization_id=OTHER)).data["total"], "100.00")
        self.assertEqual((await self.calculate_balance(counterparty_ids=[A])).data["total"], "13.50")
        self.assertEqual((await self.calculate_balance(as_of="2025-02-02T00:00:00+03:00")).data["total"], "21.00")
        self.assertEqual(len(self.balance_paths), 4)
        self.xml = self.xml.replace('СуммаBalance" Type="Edm.Double"', 'СуммаBalance" Type="Edm.Decimal"')
        await self.service.snapshot(force_refresh=True)
        fresh = await self.calculate_balance()
        self.assertEqual(fresh.data["total"], "21.00")
        self.assertNotEqual(first.sources[0]["catalog_version"], fresh.sources[0]["catalog_version"])
        self.assertEqual(len(self.balance_paths), 5)

    async def check_pending_read_after_refresh(self, *, fresh_first):
        self.reader.settings.odata_page_size = 100
        context = await self.context()
        version = self.backend.bootstrap_info["catalog_version"]
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed_read(*args):
            result = await read_balances(*args)
            if not started.is_set():
                started.set()
                await release.wait()
            return result

        with patch("services.onec_data.balances.read_balances", delayed_read):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                pending = tasks.create_task(self.calculate_balance(context=context))
                await started.wait()
                self.balances[0]["СуммаBalance"] = "110.00"
                response = await self.backend.http.get("v1/bootstrap?refresh=true")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["catalog_version"], version)
                if fresh_first:
                    fresh = await self.calculate_balance(context=context)
                release.set()
            self.assertEqual(pending.result().data["total"], "20.00")
            if not fresh_first:
                fresh = await self.calculate_balance(context=context)
            self.assertFalse(fresh.sources[0]["cache_hit"])
            self.assertEqual(fresh.data["total"], "120.00")
            cached = await self.calculate_balance(context=context)
            self.assertTrue(cached.sources[0]["cache_hit"])
            self.assertEqual(cached.data["total"], "120.00")
            self.assertEqual(len(self.balance_paths), 2)

    async def test_pending_read_cannot_repopulate_empty_cache_after_refresh(self):
        await self.check_pending_read_after_refresh(fresh_first=False)

    async def test_pending_read_cannot_overwrite_fresh_cache_after_refresh(self):
        await self.check_pending_read_after_refresh(fresh_first=True)

    async def test_disabled_cache_reads_each_time_without_logging_condition_values(self):
        self.reader.settings.onec_balance_ttl_seconds = 0
        self.reader.settings.odata_page_size = 100
        with self.assertLogs("onec_data", level="INFO") as logs:
            first = await self.calculate_balance(counterparty_ids=[A])
            self.balances[0]["СуммаBalance"] = "11.00"
            second = await self.calculate_balance(counterparty_ids=[A])
        self.assertEqual(first.data["total"], "12.50")
        self.assertEqual(second.data["total"], "13.50")
        self.assertEqual(len(self.balance_paths), 2)
        for value in (ORG, A, "Condition=", "Period=datetime"):
            self.assertNotIn(value, "".join(logs.output))

    async def test_slice_expires_at_configured_ttl_and_is_shared_between_groupings(self):
        self.reader.settings.onec_balance_ttl_seconds = 10
        self.reader.settings.odata_page_size = 100
        with patch("services.onec_data.balances.time") as clock:
            clock.monotonic.return_value = 100.0
            first = await self.calculate_balance()
            self.balances[0]["СуммаBalance"] = "11.00"
            clock.monotonic.return_value = 109.9
            grouped = await self.calculate_balance(group_by=GROUPS)
            self.assertEqual(grouped.data["total"], "20.00")
            self.assertTrue(grouped.sources[0]["cache_hit"])
            self.assertEqual(grouped.sources[0]["retrieved_at"], first.sources[0]["retrieved_at"])
            self.assertEqual(len(self.balance_paths), 1)
            clock.monotonic.return_value = 110.0
            fresh = await self.calculate_balance()
            self.assertEqual(fresh.data["total"], "21.00")
            self.assertFalse(fresh.sources[0]["cache_hit"])
            self.assertEqual(len(self.balance_paths), 2)
