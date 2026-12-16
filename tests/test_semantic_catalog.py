"""Проверка настроек, доступа и расчётов 1С при смене семантического справочника."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from scripts.check_semantic_catalog import main
from services.onec_data.models import (
    BALANCES, CASH_BALANCE, CATALOGS, METRIC_ID, MOVEMENTS, NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID,
    SALES, SALES_METRIC_ID, SUPPLIER_BALANCES,
)
from services.onec_data.semantics import DEFAULT_CATALOG, load_catalog
from services.onec_data.service import OneCDataService
from tests.test_cash_agent import MODES, ask
from tests.test_onec_cash import CashFixture
from tests.test_onec_cash_balance import CashBalanceFixture
from tests.test_onec_sales import A, B, DIRECTION, JANUARY, ORG, RANKING, TURNOVERS, sale
from tools import BackendError, create_tools


ORIGINAL = DEFAULT_CATALOG.read_text(encoding="utf-8")


def updated(section, old, new):
    header = f"[{section}]"
    before, after = ORIGINAL.split(header)
    assert old in after.split("\n[", 1)[0]
    return before + header + after.replace(old, new, 1)


def restart(case, text):
    with TemporaryDirectory() as folder:
        path = Path(folder) / "catalog.toml"
        path.write_text(text, encoding="utf-8")
        case.reader.settings.onec_semantic_catalog = path
        case.service = OneCDataService(case.reader)
        case.app.state.service = case.service


def test_offline_review_and_stable_digest(tmp_path, capsys):
    path = tmp_path / "catalog.toml"
    path.write_text("# Комментарий\n\n" + ORIGINAL, encoding="utf-8")
    assert main(["--catalog", str(path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["digest"] == load_catalog().digest
    assert len(data["metrics"]) == 7
    assert len(data["entities"]) == 8
    assert data["drafts"]["revenue"]["approval"] == "draft"
    assert main([]) == 0
    report = capsys.readouterr().out
    assert "Выручка (revenue) [draft]" in report
    assert "СуммаBalance" in report


@pytest.mark.parametrize(("old", "new"), [
    ('approval = "demo"', 'approval = "approved"'),
    ('approval = "draft"', 'approval = "demo"'),
    ('"поступило"', '"выручку"'),
    ('"поступило"', '"выручили"'),
    ('"списания"', '"поступления"'),
    ('"списания"', '"чистый денежный поток"'),
    ('"дебиторка"', '"задолженность поставщикам"'),
    (f'entity_name = "{BALANCES}"', f'entity_name = "{SUPPLIER_BALANCES}"'),
    ('method = "client_side_join"', 'method = "$expand"'),
    ('from_key = "Контрагент_Key"', 'from_key = "Организация_Key"'),
    ('to_key = "Ref_Key"', 'to_key = "Description"'),
    ('extra_dimensions = ["Договор_Key"]', 'extra_dimensions = []'),
    ('links = ["organization", "direction"]', 'links = ["organization"]'),
    ('amount_field = "Сумма"', 'amount_field = "Сумма,Period"'),
    ('amount_field = "СуммаBalance"', 'amount_field = "Договор_Key"'),
    ('revision = "1.0.0"', 'revision = "1.0.0"\nrevision = "2.0.0"'),
    ('revision = "1.0.0"', 'revision = "1.0.0"\nquery = "скрытое значение"'),
    ('synonyms = ["продажи"', 'synonyms = ["   "'),
])
def test_invalid_catalog_fails_before_network(tmp_path, capsys, old, new):
    assert old in ORIGINAL
    path = tmp_path / "invalid.toml"
    path.write_text(ORIGINAL.replace(old, new, 1), encoding="utf-8")
    assert main(["--catalog", str(path)]) == 1
    error = capsys.readouterr().err
    assert "Ошибка проверки" in error and "скрытое значение" not in error


class SemanticTests(CashBalanceFixture):
    async def test_exact_synonym_precedes_word_match_and_never_bypasses_permissions(self):
        text = updated("metrics.cash_outflows", '"списания"', '"списания", "исходящий денежный поток"')
        restart(self, text)
        context = await self.context()
        restricted = replace(context, allowed_metric_ids=context.allowed_metric_ids - {OUTFLOWS_METRIC_ID})
        for scope, expected in ((context, [OUTFLOWS_METRIC_ID]), (restricted, [])):
            result = await self.backend.call("search_metrics", {"query": "Исходящий   ДЕНЕЖНЫЙ поток?"},
                                             context=scope, timeout=10)
            self.assertEqual([item["metric_id"] for item in result.data], expected)
        restart(self, text.replace(
            'approval = "demo"\nsemantic_version = "cash-outflows-v1"', 'approval = "draft"\nsemantic_version = "cash-outflows-v1"'))
        self.assertNotIn(OUTFLOWS_METRIC_ID, (await self.context()).allowed_metric_ids)
        result = await self.backend.call("search_metrics", {"query": "исходящий денежный поток"},
                                         context=context, timeout=10)
        self.assertEqual(result.data, [])
        self.assertFalse(self.reads(MOVEMENTS))

    async def test_search_ignores_quoted_names_and_applies_user_corrections(self):
        context = await self.context()
        for question, expected in (
            ("Поступления, точнее продажи за январь", [SALES_METRIC_ID]),
            ("Не продажи, а поступления", [METRIC_ID]),
            ("По направлению деятельности „Розничные продажи“ поступило денег", [METRIC_ID]),
            ("Сколько выручили от продаж?", []),
            ("Сколько удалось выручить?", []),
            ("Продажи, точнее сколько выручено за январь?", []),
            ("Поступления и выручка", []),
            ("Не выручка", []),
        ):
            with self.subTest(question=question):
                result = await self.backend.call("search_metrics", {"query": question}, context=context, timeout=10)
                self.assertEqual([row["metric_id"] for row in result.data], expected)
        self.assertFalse(self.reads(MOVEMENTS) or self.reads(SALES))

    async def test_authorized_definitions_match_published_sources(self):
        context = await self.context()
        self.assertEqual(len(context.allowed_metric_ids), 7)
        for key in context.allowed_metric_ids:
            metric = (await self.backend.call("get_metric_definition", {"metric_id": key},
                                              context=context, timeout=10)).data
            schema = (await self.backend.call("get_entity_schema", {"entity_name": metric["entity_name"]},
                                              context=context, timeout=10)).data
            self.assertEqual(schema["expand_paths"], [])
            self.assertTrue(schema["name"] and schema["description"] and schema["synonyms"])
            self.assertEqual(metric["approval"], "demo")
            self.assertEqual(metric["catalog_version"], self.backend.bootstrap_info["catalog_version"])
            self.assertEqual(metric["semantic_digest"], self.service.catalog.digest)
            self.assertEqual(metric["relationships"], schema["relationships"])
            fields = schema.get("balance_fields", schema["fields"])
            self.assertIn(metric["amount_field"], fields)
            self.assertTrue(set(metric["dimensions"]) <= fields.keys())
            for link in metric["relationships"]:
                self.assertEqual(link["method"], "client_side_join")
                self.assertIn(link["from_key"], fields)
                self.assertEqual(link["to_key"], "Ref_Key")
                self.assertIn(link["target"], context.allowed_entity_names)
        self.assertFalse(any(self.reads(name) for name in (MOVEMENTS, SALES, BALANCES, SUPPLIER_BALANCES, CASH_BALANCE)))

    async def test_links_do_not_reveal_restricted_catalogs(self):
        tag = f'<EntityType Name="{SALES}">'
        self.xml = self.xml.replace(tag, tag + '<NavigationProperty Name="Контрагент" Relationship="Catalog_Контрагенты"/>')
        context = await self.context()
        target = CATALOGS["counterparty"]
        scope = replace(context, allowed_entity_names=context.allowed_entity_names - {target})
        for operation, arguments in (("get_entity_schema", {"entity_name": SALES}),
                                     ("get_metric_definition", {"metric_id": SALES_METRIC_ID}),
                                     ("search_metrics", {"query": "продажи"})):
            data = (await self.backend.call(operation, arguments, context=scope, timeout=10)).data
            item = data[0] if isinstance(data, list) else data
            self.assertEqual({link["target"] for link in item["relationships"]},
                             {CATALOGS["organization"], CATALOGS["direction"]})
            self.assertNotIn(target, json.dumps(item, ensure_ascii=False))

    async def test_revenue_is_never_an_executable_alias(self):
        context = await self.context()
        self.assertNotIn("revenue", context.allowed_metric_ids)
        for query in ("выручка", "сумма выручки от продаж", "топ контрагентов по выручке"):
            result = await self.backend.call("search_metrics", {"query": query}, context=context, timeout=10)
            self.assertEqual(result.data, [])
            self.assertTrue(result.warnings)
        result = await self.backend.call("search_metrics", {"query": "продажи, а не выручку"}, context=context, timeout=10)
        self.assertEqual([m["metric_id"] for m in result.data], [SALES_METRIC_ID])
        forged = replace(context, allowed_metric_ids=context.allowed_metric_ids | {"revenue"})
        with self.assertRaises(BackendError) as error:
            await self.calculate(context=forged, metric_id="revenue")
        self.assertEqual(error.exception.code, "METRIC_NOT_FOUND")
        self.assertEqual(self.reads(SALES), [])

    async def test_changed_synonym_invalidates_plan_even_without_manual_version_bump(self):
        context = await self.context()
        info = self.backend.bootstrap_info
        tools = {tool.name: tool for tool in create_tools(self.backend, context)}
        args = {"metric_id": SALES_METRIC_ID, "organization_id": ORG, "period": JANUARY,
                "filters": {}, "group_by": []}
        definition = (await tools["get_metric_definition"].ainvoke({"metric_id": SALES_METRIC_ID}))["data"]
        plan = {"metric_id": SALES_METRIC_ID, "organization_id": ORG, "catalog_version": info["catalog_version"],
                "semantic_version": definition["semantic_version"],
                "steps": [{"step_id": "sales", "tool": TURNOVERS, "arguments": args}]}
        self.assertTrue((await tools["submit_query_plan"].ainvoke({"plan": plan}))["ok"])
        restart(self, updated("metrics.sales_turnovers", '"продано"', '"реализации"'))
        after = await self.backend.bootstrap()
        self.assertNotEqual(info["catalog_version"], after.catalog_version)
        found = await self.backend.call("search_metrics", {"query": "реализации"}, context=context, timeout=10)
        self.assertEqual([metric["metric_id"] for metric in found.data], [SALES_METRIC_ID])
        self.assertEqual((await tools[TURNOVERS].ainvoke(args))["error"]["code"], "STALE_PLAN")
        fresh = {tool.name: tool for tool in create_tools(self.backend, context)}
        self.assertEqual((await fresh["submit_query_plan"].ainvoke({"plan": plan}))["error"]["code"], "STALE_PLAN")
        self.assertFalse(self.reads(SALES))

    async def test_sales_and_ranking_use_configured_amount_in_query_and_total(self):
        self.xml = self.xml.replace('<Property Name="Сумма" Type="Edm.Double"/>',
                                    '<Property Name="Сумма" Type="Edm.Double"/><Property Name="СуммаУчета" Type="Edm.Decimal"/>')
        self.sales = [sale(1, A, "50", СуммаУчета="1.25"), sale(2, B, "10", СуммаУчета="3.50")]
        restart(self, updated(f'entities."{SALES}"', '"Сумма"', '"СуммаУчета"'))
        for operation in (TURNOVERS, RANKING):
            result = await self.calculate(operation, **({"limit": 1} if operation == RANKING else {}))
            self.assertEqual(result.data["total"], "4.75")
            self.assertEqual(result.sources[0]["amount_field"], "СуммаУчета")
            self.assertIn("СуммаУчета", result.sources[0]["aggregation"])
            self.assertEqual(result.sources[0]["semantic_digest"], self.service.catalog.digest)
            if operation == RANKING:
                self.assertEqual(result.data["rows"][0]["counterparty_id"], B)
        for params in self.reads(SALES):
            fields = params["$select"].split(",")
            self.assertIn("СуммаУчета", fields)
            self.assertNotIn("Сумма", fields)

    async def test_missing_or_wrong_amount_field_never_falls_back_to_default(self):
        for field in ("НетТакогоПоля", "Active"):
            restart(self, updated(f'entities."{SALES}"', '"Сумма"', f'"{field}"'))
            scope = await self.context()
            self.assertNotIn(SALES_METRIC_ID, scope.allowed_metric_ids)
            self.assertIn(METRIC_ID, scope.allowed_metric_ids)
            restart(self, updated(f'entities."{MOVEMENTS}"', '"Сумма"', f'"{field}"'))
            with self.assertRaises(BackendError) as error:
                await self.context()
            self.assertEqual(error.exception.code, "INVALID_SCHEMA")
        self.assertFalse(self.reads(MOVEMENTS) or self.reads(SALES))


class MovementMappingTests(CashFixture):
    async def assert_unsupported(self, question, operation, *, history="", direction=None):
        for mode in MODES:
            with self.subTest(mode=mode, question=question, operation=operation):
                self.requests.clear()
                self.backend.calls.clear()
                selected = DIRECTION if direction and mode == "tools" else direction
                result = await ask(self, mode, question, operation, history=history, direction=selected)
                self.assertEqual((result.error or {}).get("code"), "UNSUPPORTED_METRIC", result.message)
                self.assertIsNone(result.plan)
                self.assertFalse(any(call["operation"] == operation for call in self.backend.calls))
                self.assertFalse(self.reads(MOVEMENTS) or self.reads(SALES))

    async def test_compound_synonym_in_question_with_period(self):
        restart(self, updated("metrics.cash_outflows", '"списания"', '"списания", "исходящий денежный поток"'))
        question = "Покажи исходящий денежный поток за январь 2025"
        result = await self.backend.call("search_metrics", {"query": question}, context=await self.context(), timeout=10)
        self.assertEqual([metric["metric_id"] for metric in result.data], [OUTFLOWS_METRIC_ID])
        for mode in MODES:
            answer = await ask(self, mode, question, "get_" + OUTFLOWS_METRIC_ID)
            self.assertEqual(answer.status, "completed", answer.message)
            self.assertEqual(answer.results[0]["data"]["total"], "40.00")

    async def test_disabled_metric_cannot_be_substituted(self):
        for disabled, question, alternative, direction in (
            (SALES_METRIC_ID, "Покажи оборот продаж за январь 2025 по направлению „Разработка ПО“",
             "get_" + METRIC_ID, "Разработка ПО"),
            (METRIC_ID, "Покажи поступления за январь 2025 по направлению „Разработка ПО“", TURNOVERS, None),
        ):
            restart(self, updated("metrics." + disabled, 'approval = "demo"', 'approval = "draft"'))
            self.assertNotIn(disabled, (await self.context()).allowed_metric_ids)
            await self.assert_unsupported(question, alternative, direction=direction)

    async def test_quoted_direction_does_not_change_revenue_to_sales(self):
        name = "Розничные продажи"
        self.catalogs[CATALOGS["direction"]][DIRECTION] = name
        for phrase in ("По направлению деятельности „Розничные продажи“", "По направлению «Розничные продажи»",
                       '"Розничные продажи"'):
            await self.assert_unsupported(phrase + " за январь 2025", "get_" + METRIC_ID,
                                          history="Пользователь: Какая выручка?", direction=name)

    async def test_revenue_verbs_block_sales_and_receipts(self):
        for phrase in ("Сколько выручили от продаж", "Сколько выручено", "Сколько удалось выручить",
                       "Покажи «выручку»"):
            question = phrase + " за январь 2025"
            await self.assert_unsupported(question + "?", TURNOVERS)
            await self.assert_unsupported(question + " по направлению «Разработка ПО»?", "get_" + METRIC_ID,
                                          direction="Разработка ПО")

    async def test_corrected_receipts_match_search_and_plan(self):
        context = await self.context()
        for phrase in ("Выручка, точнее поступления", "Покажи поступления, а не выручку"):
            question = phrase + " за январь 2025 по направлению «Разработка ПО»"
            with self.subTest(query=question):
                found = await self.backend.call("search_metrics", {"query": question}, context=context, timeout=10)
                self.assertEqual([item["metric_id"] for item in found.data], [METRIC_ID])
                self.assertFalse(found.warnings)
            for mode in MODES:
                with self.subTest(mode=mode, question=question):
                    direction = DIRECTION if mode == "tools" else "Разработка ПО"
                    result = await ask(self, mode, question, "get_" + METRIC_ID, direction=direction)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.plan["metric_id"], METRIC_ID)
                    self.assertEqual(result.results[0]["data"]["total"], "100.00")
                    self.assertFalse(self.reads(SALES))

    async def test_customer_grouping_preserves_the_request_for_revenue(self):
        for mode in MODES:
            result = await ask(self, mode, "По клиентам за январь 2025", TURNOVERS,
                               history="Пользователь: Какая выручка?")
            self.assertEqual(result.error["code"], "UNSUPPORTED_METRIC")
            self.assertFalse(self.reads(SALES))

    async def test_unapproved_revenue_cannot_be_replaced_with_receipts(self):
        for mode in MODES:
            direction = DIRECTION if mode == "tools" else "Разработка ПО"
            for history, question in (
                ("", "Выручка за январь 2025 по направлению «Разработка ПО»"),
                ("Пользователь: Какая выручка?", "За январь 2025 по направлению «Разработка ПО»"),
            ):
                with self.subTest(mode=mode, history=history):
                    result = await ask(self, mode, question, "get_" + METRIC_ID, history=history, direction=direction)
                    self.assertEqual(result.error["code"], "UNSUPPORTED_METRIC")
                    self.assertIsNone(result.plan)
                    self.assertFalse(self.reads(MOVEMENTS))
            changed = await ask(self, mode, "Покажи поступления за январь 2025 по направлению «Разработка ПО»",
                                "get_" + METRIC_ID, history="Пользователь: Какая выручка?", direction=direction)
            self.assertEqual(changed.status, "completed")
            self.requests.clear()

    async def test_all_movements_use_the_same_resource(self):
        self.xml = self.xml.replace('Name="Сумма"', 'Name="СуммаУчета"')
        for row in self.movements:
            row["СуммаУчета"] = "5.25"
        restart(self, updated(f'entities."{MOVEMENTS}"', '"Сумма"', '"СуммаУчета"'))
        for metric, expected in ((METRIC_ID, "5.25"), (OUTFLOWS_METRIC_ID, "10.50"), (NET_FLOW_METRIC_ID, "-5.25")):
            extra = {"direction_id": DIRECTION} if metric == METRIC_ID else {}
            result = await self.flow(metric, **extra)
            self.assertEqual(result.data["total"], expected)
            self.assertEqual(result.sources[0]["amount_field"], "СуммаУчета")
        for params in self.reads(MOVEMENTS):
            self.assertIn("СуммаУчета", params["$select"].split(","))
