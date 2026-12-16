"""Проверка выбора регистра, границы дня и отбора поставщика без внешней модели."""

from datetime import date
from unittest.mock import patch

from agent import AgentSettings, AnalyticsAgent
from scripts.check_onec import CheckIntentPlanner, CheckPlanner
from services.onec_data.models import BALANCE_METRICS, CATALOGS, SUPPLIER_BALANCES
from tests.test_onec_suppliers import A, AS_OF, B, GROUPS, ORG, OTHER, SUPPLIER_OPERATION, SupplierFixture
from tests.test_structured_agent import intent, request


CUSTOMER_OPERATION = "get_customer_balances"
MODES = ("structured", "tools")


class SupplierAgentTests(SupplierFixture):
    async def ask(self, mode, question, *, history="", operation=SUPPLIER_OPERATION,
                  span="сегодня", point=AS_OF, party=None, grouped=False, organization=None, selected_org=ORG,
                  today=date(2025, 2, 1)):
        context = await self.context()
        metric = BALANCE_METRICS[operation]
        groups = GROUPS if grouped else []
        if mode == "structured":
            selection = {**request(period=None, direction=None, organization=organization),
                         "as_of_text": span, "counterparty_text": party}
            model = CheckIntentPlanner(intent=intent(operation=operation, metric=metric,
                requests=[selection], group_by=groups, chart="bar" if grouped else None))
        else:
            definition = (await self.backend.call("get_metric_definition", {"metric_id": metric},
                                                  context=context, timeout=10)).data
            args = {"metric_id": metric, "organization_id": ORG, "as_of": point, "group_by": groups,
                    "counterparty_ids": [party] if party else []}
            model = CheckPlanner(plan={
                "metric_id": metric, "organization_id": ORG,
                "catalog_version": definition["catalog_version"], "semantic_version": definition["semantic_version"],
                "steps": [{"tool": operation, "step_id": "balance", "arguments": args}],
            })
        agent = AnalyticsAgent(model, self.backend, settings=AgentSettings(planner_mode=mode))
        return await agent.arun(question, context, current_date=today,
                                selected_organization_id=selected_org, history=history)

    async def test_tools_rejects_another_permitted_organization_before_calculation(self):
        self.catalogs[CATALOGS["organization"]][OTHER] = "Другая организация"
        result = await self.ask("tools", "Долг поставщикам на сегодня", selected_org=OTHER)
        self.assertEqual(result.status, "needs_clarification")
        self.assertIsNone(result.plan)
        self.assertFalse(self.supplier_paths + self.balance_paths)

    async def test_wrong_balance_source_version_does_not_reach_the_answer(self):
        original = self.service.call

        async def changed(request):
            result = await original(request)
            if request.operation == SUPPLIER_OPERATION:
                result.sources[0]["semantic_version"] = "customer-balances-v1"
            return result

        for mode in MODES:
            with self.subTest(mode=mode), patch.object(self.service, "call", changed):
                result = await self.ask(mode, "Долг поставщикам на сегодня")
                self.assertEqual(result.status, "failed")
                self.assertEqual(result.error["code"], "INVALID_RESULT")
                self.assertFalse(result.results)

    async def test_explicit_supplier_without_role_cannot_be_ignored(self):
        question = "Сколько мы должны Альфа на сегодня?"
        for mode in MODES:
            with self.subTest(mode=mode):
                missed = await self.ask(mode, question)
                self.assertEqual(missed.status, "needs_clarification")
                self.assertIsNone(missed.plan)
                result = await self.ask(mode, question, party=A if mode == "tools" else "Альфа")
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(result.results[0]["data"]["total"], "31.25")

    async def test_customer_target_uses_only_supplier_balance(self):
        org_name = "ООО «Демо-Софт»"
        self.catalogs[CATALOGS["organization"]][ORG] = org_name
        question = "Задолженность перед поставщиками на конец января 2025 по ООО «Демо-Софт»."
        for mode in MODES:
            with self.subTest(mode=mode):
                result = await self.ask(mode, question, span="конец января 2025", organization=org_name)
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(result.results[0]["arguments"]["as_of"], AS_OF)
                self.assertEqual(result.results[0]["data"]["total"], "42.00")
                self.assertEqual(result.sources[0]["entity"], SUPPLIER_BALANCES)
                self.assertIn("поставщик", result.message.lower())
                self.assertNotIn("покупател", result.message.lower())
        self.assertTrue(self.supplier_paths)
        self.assertFalse(self.balance_paths)

    async def test_supplier_filter_grouping_and_chart(self):
        for mode in MODES:
            for name in ("Альфа", A):
                with self.subTest(mode=mode, name=name):
                    question = f"Сколько мы должны поставщику «{name}» на сегодня без зачёта авансов? Покажи диаграмму."
                    result = await self.ask(mode, question, party=A if mode == "tools" else name, grouped=True)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["arguments"]["counterparty_ids"], [A])
                    self.assertEqual(result.results[0]["data"]["total"], "31.25")
                    self.assertIn("Альфа", result.message)
                    if mode == "structured":
                        self.assertEqual(result.charts[0]["points"][0]["label"], "Альфа")
                        self.assertIn("поставщик", result.charts[0]["title"].lower())
        self.assertFalse(self.balance_paths)

    async def test_date_only_clarification_keeps_supplier_and_filter(self):
        history = 'user: Кредиторская задолженность перед поставщиком «Бета» на 31.01.2025?\nassistant: Долг покупателей?'
        for mode in MODES:
            with self.subTest(mode=mode):
                result = await self.ask(mode, "А на конец дня?", history=history, span="31.01.2025",
                                        party=B if mode == "tools" else "Бета")
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(result.results[0]["arguments"]["as_of"], AS_OF)
                self.assertEqual(result.results[0]["data"]["total"], "10.75")

    async def test_switching_roles_clears_a_previous_filter(self):
        for mode in MODES:
            for history, question, operation, total in (
                ("user: Долг покупателя Альфа на сегодня", "А теперь перед поставщиками?", SUPPLIER_OPERATION, "42.00"),
                ("user: Долг поставщику Альфа на сегодня", "А теперь долг покупателей?", CUSTOMER_OPERATION, "20.00"),
                ("user: Долг покупателей на сегодня\nuser: А по «Альфа»?", "Теперь поставщикам", SUPPLIER_OPERATION, "42.00"),
                ("user: Долг поставщикам на сегодня\nuser: А по «Альфа»?", "Теперь покупатели", CUSTOMER_OPERATION, "20.00"),
            ):
                with self.subTest(mode=mode, operation=operation):
                    stale = await self.ask(mode, question, history=history, operation=operation,
                                           party=A if mode == "tools" else "Альфа")
                    self.assertEqual(stale.status, "needs_clarification", stale.message)
                    self.assertIsNone(stale.plan)
                    result = await self.ask(mode, question, history=history, operation=operation)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["arguments"]["counterparty_ids"], [])
                    self.assertEqual(result.results[0]["data"]["total"], total)

    async def test_reverse_direction_requires_clarification_before_reading_any_balance(self):
        for mode in MODES:
            for question in ("Сколько нам задолжали поставщики на сегодня?",
                             "Сколько поставщики должны нашей организации на сегодня?",
                             "Какой долг поставщиков перед нашей компанией на сегодня?",
                             "Сколько поставщики задолжали нам на сегодня?",
                             "Сколько наша организация должна покупателям на сегодня?"):
                for operation in (SUPPLIER_OPERATION, CUSTOMER_OPERATION):
                    with self.subTest(mode=mode, question=question, operation=operation):
                        result = await self.ask(mode, question, operation=operation)
                        self.assertEqual(result.status, "needs_clarification", result.message)
                        self.assertIsNone(result.plan)
        self.assertFalse(self.balance_paths + self.supplier_paths)

    async def test_inline_date_change_preserves_current_register_and_supplier(self):
        history = "user: Долг покупателей на сегодня"
        for mode in MODES:
            for subject, party, total in (("Долг поставщикам", None, "42.00"),
                                          ("Долг перед поставщиком «Альфа»", A if mode == "tools" else "Альфа", "31.25")):
                with self.subTest(mode=mode, subject=subject):
                    question = subject + " на сегодня, точнее на конец дня"
                    options = {"history": history, "point": "2025-02-02T00:00:00+03:00", "party": party}
                    wrong = await self.ask(mode, question, operation=CUSTOMER_OPERATION, **options)
                    self.assertNotEqual(wrong.status, "completed")
                    self.assertIsNone(wrong.plan)
                    result = await self.ask(mode, question, **options)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["arguments"]["as_of"], options["point"])
                    self.assertEqual(result.results[0]["arguments"]["counterparty_ids"], [A] if party else [])
                    self.assertEqual(result.results[0]["data"]["total"], total)
        self.assertFalse(self.balance_paths)

    async def test_inline_correction_changes_just_the_named_parameter(self):
        for mode in MODES:
            for question, span, expected in (
                ("Долг поставщикам на сегодня, точнее на 31.01.2025", "31.01.2025", "2025-01-31T00:00:00+03:00"),
                ("Долг поставщикам на конец дня 31.01.2025, точнее 30.01.2025", "30.01.2025", "2025-01-31T00:00:00+03:00"),
                ("Долг поставщикам на начало дня 31.01.2025, вернее на конец дня", "31.01.2025", AS_OF),
                ("Долг покупателей на сегодня, точнее перед поставщиками", "сегодня", AS_OF),
                ("Задолженность нашей организации перед поставщиками на сегодня", "сегодня", AS_OF),
            ):
                with self.subTest(mode=mode, question=question):
                    result = await self.ask(mode, question, span=span, point=expected)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["arguments"]["as_of"], expected)
                    self.assertEqual(result.sources[0]["entity"], SUPPLIER_BALANCES)
        self.assertFalse(self.balance_paths)

    async def test_named_party_in_a_correction_or_total_overrides_history(self):
        for mode in MODES:
            for question in ("Долг перед поставщиком Альфа на сегодня, точнее Бета",
                             "Покажи общий итог по Бета на сегодня",
                             "Покажи общий итог по поставщику «Бета» на сегодня"):
                with self.subTest(mode=mode, question=question):
                    history = "user: Долг перед поставщиком Альфа на сегодня"
                    for wrong_party in (None, A if mode == "tools" else "Альфа"):
                        wrong = await self.ask(mode, question, history=history, party=wrong_party)
                        self.assertEqual(wrong.status, "needs_clarification", wrong.message)
                        self.assertIsNone(wrong.plan)
                    result = await self.ask(mode, question, history=history, party=B if mode == "tools" else "Бета")
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["arguments"]["counterparty_ids"], [B])
                    self.assertEqual(result.results[0]["data"]["total"], "10.75")

    async def test_request_for_total_clears_the_previous_party_and_rejects_stale_filter(self):
        for mode in MODES:
            for subject, operation, total in (("перед поставщиком", SUPPLIER_OPERATION, "42.00"),
                                               ("покупателя", CUSTOMER_OPERATION, "20.00")):
                with self.subTest(mode=mode, operation=operation):
                    history = f"user: Долг {subject} „Альфа“ на сегодня"
                    question = "Покажи общий итог на сегодня"
                    calls = len(self.backend.calls)
                    stale = await self.ask(mode, question, operation=operation, history=history,
                                           party=A if mode == "tools" else "Альфа")
                    self.assertEqual(stale.status, "needs_clarification", stale.message)
                    self.assertIsNone(stale.plan)
                    self.assertFalse(any(c["operation"] == operation for c in self.backend.calls[calls:]))
                    result = await self.ask(mode, question, operation=operation, history=history)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["arguments"]["counterparty_ids"], [])
                    self.assertEqual(result.results[0]["data"]["total"], total)

    async def test_date_only_correction_keeps_end_of_day_and_rejects_a_stale_cutoff(self):
        result = await self.ask("tools", "Долг поставщикам на конец дня 31.01.2025, точнее 30.01.2025",
                                point="2025-01-30T00:00:00+03:00")
        self.assertEqual(result.status, "needs_clarification")
        self.assertFalse(self.balance_paths + self.supplier_paths)

    async def test_current_month_balance_uses_calendar_boundaries(self):
        for mode in MODES:
            for today in (date(2025, 2, 1), date(2025, 2, 14), date(2025, 2, 28), date(2024, 2, 29), date(2025, 12, 15)):
                for boundary in ("начало", "конец"):
                    with self.subTest(mode=mode, today=today, boundary=boundary):
                        start = today.replace(day=1)
                        end = date(today.year, 3, 1) if today.month == 2 else date(2026, 1, 1)
                        expected = (start if boundary == "начало" else end).isoformat() + "T00:00:00+03:00"
                        span = boundary + " текущего месяца"
                        result = await self.ask(mode, "Долг поставщикам на " + span, span=span, point=expected, today=today)
                        self.assertEqual(result.status, "completed", result.message)
                        self.assertEqual(result.results[0]["arguments"]["as_of"], expected)

    async def test_first_day_does_not_make_a_partial_month_a_valid_cutoff(self):
        for mode in MODES:
            result = await self.ask(mode, "Долг поставщикам за текущий месяц", span="текущий месяц")
            self.assertEqual(result.status, "needs_clarification")
        stale = await self.ask("tools", "Долг поставщикам на конец текущего месяца",
                               point="2025-02-02T00:00:00+03:00")
        self.assertEqual(stale.status, "needs_clarification")
        self.assertFalse(self.balance_paths + self.supplier_paths)

    async def test_ambiguous_mismatched_or_unsupported_question_does_not_read_either_register(self):
        for mode in MODES:
            for question, history, operation, status in (
                ("Долг покупателей на сегодня", "", SUPPLIER_OPERATION, "failed"),
                ("Долг поставщикам на сегодня", "", CUSTOMER_OPERATION, "failed"),
                ("На сегодня", "user: Какая кредиторская задолженность?", CUSTOMER_OPERATION, "failed"),
                ("На сегодня", "user: Долг покупателей?\nassistant: Долг поставщикам?", SUPPLIER_OPERATION, "failed"),
                ("Задолженность на сегодня", "", SUPPLIER_OPERATION, "needs_clarification"),
                ("Кто кому должен на сегодня?", "", SUPPLIER_OPERATION, "needs_clarification"),
                ("Долг покупателей и поставщиков на сегодня", "", SUPPLIER_OPERATION, "needs_clarification"),
                ("Сколько поставщики должны нам на сегодня?", "", SUPPLIER_OPERATION, "needs_clarification"),
                ("Долг поставщиков перед нами на сегодня", "", SUPPLIER_OPERATION, "needs_clarification"),
                ("Список поставщиков на сегодня", "", SUPPLIER_OPERATION, "needs_clarification"),
                ("Просрочка поставщикам на сегодня", "", SUPPLIER_OPERATION, "failed"),
                ("Авансы поставщикам на сегодня", "", SUPPLIER_OPERATION, "failed"),
                ("Долг поставщикам с зачётом авансов на сегодня", "", SUPPLIER_OPERATION, "failed"),
                ("Долг поставщикам на сегодня в 15 ч.", "", SUPPLIER_OPERATION, "needs_clarification"),
                ("Долг перед поставщиком «Альфа» на сегодня", "", SUPPLIER_OPERATION, "needs_clarification"),
                ("Долг с разбивкой по поставщикам на сегодня", "", SUPPLIER_OPERATION, "needs_clarification"),
            ):
                with self.subTest(mode=mode, question=question, operation=operation):
                    result = await self.ask(mode, question, history=history, operation=operation)
                    self.assertEqual(result.status, status, result.message)
                    if status == "failed":
                        self.assertEqual(result.error["code"], "UNSUPPORTED_METRIC")
                    self.assertIsNone(result.plan)
                    self.assertFalse(result.results)
            result = await self.ask(mode, "Теперь перед поставщиком «Бета»",
                                    history="user: Долг перед поставщиком Альфа на сегодня",
                                    party=A if mode == "tools" else "Альфа")
            self.assertEqual(result.status, "needs_clarification")
        self.assertFalse(self.balance_paths + self.supplier_paths)
