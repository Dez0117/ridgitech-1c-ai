"""Сверка реквизитов методики для каждого источника в обоих режимах агента."""

from unittest.mock import patch

from agent.presentation import verify_results
from services.onec_data.models import SALES, SALES_METRIC_ID
from tests.test_cash_agent import MODES, ask
from tests.test_onec_sales import SalesFixture, TURNOVERS


QUESTION = "Покажи продажи за январь 2025"
REPLACEMENTS = {"amount_field": "СуммаБезНДС", "semantic_digest": "0" * 16, "catalog_revision": "9.0.0"}


class SemanticSourceTests(SalesFixture):
    async def test_changed_source_fields_are_rejected_even_for_an_empty_result(self):
        original = self.backend.call
        for empty in (False, True):
            if empty:
                self.sales.clear()
            for mode in MODES:
                for field, value in REPLACEMENTS.items():
                    with self.subTest(empty=empty, mode=mode, field=field):
                        async def changed(operation, *args, **kwargs):
                            result = await original(operation, *args, **kwargs)
                            if operation == TURNOVERS:
                                self.assertEqual(not result.data["rows"], empty)
                                result.sources[0][field] = value
                            return result

                        with patch.object(self.backend, "call", changed):
                            result = await ask(self, mode, QUESTION, TURNOVERS)
                        self.assertEqual(result.status, "failed")
                        self.assertEqual(result.error["code"], "INVALID_RESULT")
                        self.assertFalse(result.results or result.sources or result.charts or result.verification)

    async def test_additional_source_cannot_omit_required_field(self):
        original = self.backend.call

        async def missing(operation, *args, **kwargs):
            result = await original(operation, *args, **kwargs)
            if operation == TURNOVERS:
                result.sources.append({k: v for k, v in result.sources[0].items() if k != "amount_field"})
            return result

        with patch.object(self.backend, "call", missing):
            for mode in MODES:
                with self.subTest(mode=mode):
                    result = await ask(self, mode, QUESTION, TURNOVERS)
                    self.assertEqual(result.error["code"], "INVALID_RESULT")
                    self.assertFalse(result.results or result.sources)

    async def test_digest_must_match_catalog_version_before_execution(self):
        original = self.backend.call

        async def invalid_digest(operation, arguments, **kwargs):
            result = await original(operation, arguments, **kwargs)
            if operation == "get_metric_definition" and arguments["metric_id"] == SALES_METRIC_ID:
                result.data["semantic_digest"] = "0" * 16
            return result

        with patch.object(self.backend, "call", invalid_digest):
            for mode in MODES:
                with self.subTest(mode=mode):
                    result = await ask(self, mode, QUESTION, TURNOVERS)
                    self.assertEqual(result.error["code"], "INVALID_DEFINITION")
                    self.assertFalse(self.reads(SALES))

    async def test_verification_uses_the_initial_structured_catalog(self):
        result = await ask(self, "structured", QUESTION, TURNOVERS)
        self.assertEqual(result.status, "completed", result.message)
        definition = (await self.backend.call("get_metric_definition", {"metric_id": SALES_METRIC_ID},
                                              context=await self.context(), timeout=10)).data
        for field, value in REPLACEMENTS.items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_results(result.plan, result.results, {SALES_METRIC_ID: {**definition, field: value}})
