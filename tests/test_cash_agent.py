"""Оба режима агента на тестовых движениях и банковских остатках без внешнего доступа."""

from datetime import date
from unittest.mock import patch

from agent import AgentSettings, AnalyticsAgent
from agent.evaluation import Expected, grade
from scripts.check_onec import CheckIntentPlanner, CheckPlanner
from services.onec_data.models import CASH_BALANCE, CATALOGS, MOVEMENTS
from tests.test_onec_cash import CashFixture, DIRECTION, JANUARY, ORG, SECOND_DIRECTION
from tests.test_onec_cash_balance import CashBalanceFixture
from tests.test_structured_agent import IntentModel, intent, request


MODES = ("structured", "tools")
NET, OUT, CASH = "get_net_cash_flow", "get_cash_outflows", "get_cash_balance"
FEBRUARY = {"start": "2025-02-01", "end_exclusive": "2025-03-01"}
JAN_START, FEB_START = "2025-01-01T00:00:00+03:00", "2025-02-01T00:00:00+03:00"


async def ask(fixture, mode, question, operation, *, history="", direction=None, periods=(JANUARY,),
              spans=("январь 2025",), points=(FEB_START,), chart=None):
    context = await fixture.context()
    metric = operation.removeprefix("get_")
    definition = (await fixture.backend.call("get_metric_definition", {"metric_id": metric},
                                              context=context, timeout=10)).data
    at_date = definition["time_kind"] == "as_of"
    if mode == "structured":
        requests = [{**request(period=None if at_date else span, direction=direction), "as_of_text": span if at_date else None}
                    for span in spans]
        model = CheckIntentPlanner(intent=intent(operation=operation, metric=metric, requests=requests, chart=chart))
    else:
        windows = [{"as_of": point} for point in points] if at_date else [{"period": period} for period in periods]
        steps = []
        for index, window in enumerate(windows):
            args = {"metric_id": metric, "organization_id": ORG, **window}
            if direction:
                args["direction_id"] = direction
            steps.append({"tool": operation, "step_id": f"cash_{index}", "arguments": args})
        model = CheckPlanner(plan={
            "metric_id": metric, "organization_id": ORG, "steps": steps,
            "semantic_version": definition["semantic_version"], "catalog_version": definition["catalog_version"],
        })
    agent = AnalyticsAgent(model, fixture.backend, settings=AgentSettings(planner_mode=mode))
    return await agent.arun(question, context, current_date=date(2025, 2, 1),
                            selected_organization_id=ORG, history=history)


class CashFlowAgentTests(CashFixture):
    async def test_unambiguous_difference_survives_model_refusal_and_still_uses_verified_plan(self):
        question = "Из поступлений за январь 2025 по направлению «Разработка ПО» вычти расходы за тот же месяц по тому же направлению."
        for status in ("unsupported", "needs_clarification"):
            model = IntentModel(outputs=[intent(status=status, metric=None, operation=None, message="Уточните")])
            result = await AnalyticsAgent(model, self.backend).arun(
                question, await self.context(), current_date=date(2025, 2, 1), selected_organization_id=ORG)
            self.assertEqual(result.status, "completed", result.message)
            self.assertEqual(result.results[0]["data"]["total"], "70.00")
            self.assertEqual(result.plan["steps"][0]["tool"], NET)
            self.assertEqual(result.verification["status"], "passed")
            self.assertEqual(next(e for e in result.trace if e["event"] == "intent")["data"]["status"], status)
            self.assertTrue(any(e["event"] == "intent_recovery" for e in result.trace))

    async def test_difference_refusal_is_kept_for_ambiguous_or_mixed_filters(self):
        question = "Из поступлений за январь 2025 по «Разработка ПО» вычти выбытия за тот же месяц по этому направлению."
        for variant in (question.replace("тот же месяц", "1 февраля 2025"),
                        question.replace("январь 2025", "первый квартал 2025"),
                        question.replace("Из поступлений", "Из поступлений в процентах"),
                        question.replace("этому направлению", "Обучению"),
                        question.replace("направлению", "направлению без налогов"),
                        question.replace("Разработка ПО", "Разработка игр"),
                        question.replace("январь 2025", "месяц"),
                        question.replace("вычти", "не вычти"),
                        question.replace("поступлений", "расходов").replace("выбытия", "поступления")):
            model = IntentModel(outputs=[intent(status="unsupported", metric=None, operation=None)])
            result = await AnalyticsAgent(model, self.backend).arun(
                variant, await self.context(), current_date=date(2025, 2, 1), selected_organization_id=ORG)
            self.assertIsNone(result.plan, variant)
            self.assertFalse(self.reads(MOVEMENTS), variant)

    async def test_signed_flow_comparison_by_direction(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                question = "Сравни чистый денежный поток по направлению «Разработка ПО» за январь 2025 и февраль 2025. Построй график."
                result = await ask(self, mode, question, NET, direction=DIRECTION if mode == "tools" else "Разработка ПО",
                                   spans=("январь 2025", "февраль 2025"), periods=(JANUARY, FEBRUARY), chart="line")
                expected = Expected(status="completed", totals=["70.00", "-15.00"], tools=[NET, NET],
                                    comparison_delta="85.00", source_kind="odata", verified=mode == "structured",
                                    chart_type="line" if mode == "structured" else None)
                checked = grade(result, expected)
                self.assertTrue(checked["passed"], (result.message, checked))
                self.assertIn("Поступления минус выбытия", result.message)
                self.assertTrue(all(row["arguments"]["direction_id"] == DIRECTION for row in result.results))
                if mode == "structured":
                    self.assertEqual([p["label"] for p in result.charts[0]["points"]],
                                     ["Разработка ПО / 01.01.2025 - 31.01.2025", "Разработка ПО / 01.02.2025 - 28.02.2025"])
                    first, second = result.charts[0]["points"]
                    first["label"] = first["label"].replace("Разработка ПО", "Обучение")
                    self.assertFalse(grade(result, expected)["checks"]["chart_labels"])
                    first["label"] = second["label"]
                    self.assertFalse(grade(result, expected)["passed"])

    async def test_accrued_expenses_are_not_cash_outflows(self):
        for mode in MODES:
            for question in ("Начисленные расходы за январь 2025", "Бухгалтерские расходы за январь 2025",
                             "Расходы по методу начисления за январь 2025",
                             "Расходы за январь 2025 по бухучёту"):
                with self.subTest(mode=mode, question=question):
                    result = await ask(self, mode, question, OUT)
                    self.assertEqual(result.status, "needs_clarification", result.message)
                    self.assertIsNone(result.plan)
        self.assertFalse(self.reads(MOVEMENTS))

    async def test_purpose_before_or_after_period_cannot_be_ignored(self):
        for mode in MODES:
            for purpose in ("транспорт", "закупку оборудования"):
                for phrase in (f"на {purpose} за январь 2025", f"за январь 2025 на {purpose}"):
                    with self.subTest(mode=mode, phrase=phrase):
                        result = await ask(self, mode, f"Сколько денег потратили {phrase}?", OUT)
                        self.assertEqual(result.status, "needs_clarification", result.message)
                        self.assertIsNone(result.plan)
        self.assertFalse(self.reads(MOVEMENTS))

    async def test_range_is_one_window_even_with_relative_endpoint_or_named_months(self):
        for mode in MODES:
            for span, end, total in (("с 1 января 2025 до сегодняшнего дня", "2025-02-01", "40.00"),
                                     ("с 1 января 2025 по вчера", "2025-02-01", "40.00"),
                                     ("с января до марта 2025 года", "2025-03-01", "65.00"),
                                     ("с января по февраль 2025", "2025-03-01", "65.00")):
                with self.subTest(mode=mode, span=span):
                    period = {**JANUARY, "end_exclusive": end}
                    result = await ask(self, mode, f"Расходы {span}", OUT, spans=(span,), periods=(period,))
                    self.assertEqual(result.status, "completed", result.message)
                    record, = result.results
                    self.assertEqual(record["arguments"]["period"], period)
                    self.assertEqual(record["data"]["total"], total)

    async def test_relative_range_rejects_one_day_plan_before_reading(self):
        question = "Расходы с 1 января 2025 до сегодняшнего дня"
        day = {"start": "2025-02-01", "end_exclusive": "2025-02-02"}
        wrong = await ask(self, "tools", question, OUT, periods=(day,))
        self.assertEqual(wrong.status, "needs_clarification", wrong.message)
        self.assertIsNone(wrong.plan)
        self.assertFalse(self.reads(MOVEMENTS))

    async def test_total_and_explicit_outflow_filter(self):
        for mode in MODES:
            for question, tool, direction, expected in (
                ("Расходы денежных средств за январь 2025", OUT, None, "40.00"),
                ("Сколько денег ушло за январь 2025?", OUT, None, "40.00"),
                ("Чистый денежный поток за январь 2025", NET, None, "60.00"),
                ("Выбытия по направлению Разработка ПО за январь 2025", OUT, "Разработка ПО", "30.00"),
                (f"Расходы по направлению «{DIRECTION}» за январь 2025", OUT, DIRECTION, "30.00"),
            ):
                with self.subTest(mode=mode, question=question):
                    result = await ask(self, mode, question, tool, direction=DIRECTION if mode == "tools" and direction else direction)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["data"]["total"], expected)
                    self.assertEqual(result.sources[0]["entity"], MOVEMENTS)
                    self.assertEqual(result.sources[0]["direction_id"], DIRECTION if direction else None)

    async def test_unquoted_direction_is_not_a_sales_request(self):
        self.catalogs[CATALOGS["direction"]][DIRECTION] = "Продажа оборудования"
        for mode in MODES:
            question = "Сколько денег ушло по направлению Продажа оборудования за январь 2025?"
            result = await ask(self, mode, question, OUT, direction=DIRECTION if mode == "tools" else "Продажа оборудования")
            self.assertEqual(result.status, "completed", result.message)
            self.assertEqual(result.results[0]["data"]["total"], "30.00")

    async def test_bare_correction_changes_direction_but_keeps_period(self):
        question = "Расходы по направлению Разработка ПО за январь 2025, точнее Обучение"
        for mode in MODES:
            with self.subTest(mode=mode):
                stale = await ask(self, mode, question, OUT, direction=DIRECTION if mode == "tools" else "Разработка ПО")
                self.assertEqual(stale.status, "needs_clarification", stale.message)
                self.assertFalse(any(event["event"] == "calculation" for event in stale.trace))
                result = await ask(self, mode, question, OUT, direction=SECOND_DIRECTION if mode == "tools" else "Обучение")
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(result.results[0]["data"]["total"], "10.00")

    async def test_exclusions_and_multiple_directions_must_not_be_reduced_to_one(self):
        for mode in MODES:
            for selection in ("кроме направления «Разработка ПО»", "без направления «Разработка ПО»",
                              "без направления Разработка ПО", "без направления Обучение",
                              "по направлению «Разработка ПО» и Обучение", "по направлению Обучение и «Разработка ПО»",
                              "по направлению Разработка ПО, Обучение"):
                with self.subTest(mode=mode, selection=selection):
                    for direction in (None, DIRECTION if mode == "tools" else "Разработка ПО"):
                        result = await ask(self, mode, f"Расходы за январь 2025 {selection}", OUT, direction=direction)
                        self.assertEqual(result.status, "needs_clarification", result.message)
                        self.assertIsNone(result.plan)
        self.assertFalse(self.reads(MOVEMENTS))

    async def test_date_followup_keeps_the_direction_and_total_clears_it(self):
        history = "user: Расходы по направлению «Разработка ПО» за февраль 2025\nassistant: Чистый поток?"
        for mode in MODES:
            with self.subTest(mode=mode):
                direction = DIRECTION if mode == "tools" else "Разработка ПО"
                for question in ("А за январь 2025?", "А расходы за январь 2025?"):
                    before = len(self.reads(MOVEMENTS))
                    wrong = await ask(self, mode, question, OUT, history=history)
                    self.assertEqual(wrong.status, "needs_clarification", wrong.message)
                    self.assertIsNone(wrong.plan)
                    self.assertEqual(len(self.reads(MOVEMENTS)), before)
                    selected = await ask(self, mode, question, OUT, history=history, direction=direction)
                    self.assertEqual(selected.status, "completed", selected.message)
                    self.assertEqual(selected.results[0]["data"]["total"], "30.00")
                for question in ("Покажи общий итог за январь 2025", "А по всем направлениям за январь 2025?",
                                 "А все расходы организации за январь 2025?", "Расходы по организации целиком за январь 2025",
                                 "Расходы без направления за январь 2025", "А расходы за январь 2025 без направления?"):
                    stale = await ask(self, mode, question, OUT, history=history, direction=direction)
                    self.assertEqual(stale.status, "needs_clarification", stale.message)
                    total = await ask(self, mode, question, OUT, history=history)
                    self.assertEqual(total.status, "completed", total.message)
                    self.assertEqual(total.results[0]["data"]["total"], "40.00")

    async def test_history_resolves_metric_period_and_direction_independently(self):
        history = "user: Расходы по направлению «Разработка ПО» за январь 2025\nuser: А расходы за февраль 2025?"
        for mode in MODES:
            direction = DIRECTION if mode == "tools" else "Разработка ПО"
            newer = SECOND_DIRECTION if mode == "tools" else "Обучение"
            with self.subTest(mode=mode):
                result = await ask(self, mode, "А чистый денежный поток?", NET, history=history,
                                   direction=direction, periods=(FEBRUARY,), spans=("февраль 2025",))
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(result.results[0]["data"]["total"], "-15.00")
                result = await ask(self, mode, "Расходы по «Обучение» за январь 2025", OUT, history=history,
                                   direction=newer)
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(result.results[0]["data"]["total"], "10.00")
                for reset in ("Остаток денег на сегодня", "Общий итог за февраль 2025", "Долг покупателей на сегодня",
                              "Сумма продаж за вчера"):
                    stale = await ask(self, mode, "Расходы за январь 2025", OUT, history=history + "\nuser: " + reset,
                                      direction=direction)
                    self.assertEqual(stale.status, "needs_clarification", stale.message)
                    result = await ask(self, mode, "Расходы за январь 2025", OUT, history=history + "\nuser: " + reset)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["data"]["total"], "40.00")

    async def test_dropped_or_substituted_filters_and_dates_do_not_read_movements(self):
        for mode in MODES:
            for question, supplied in (
                ("Расходы по направлению «Разработка ПО» за январь 2025", None),
                ("Расходы по направлению «Разработка ПО» за январь 2025", "Обучение"),
                ("Расходы по направлению «Обучение новое» за январь 2025", "Обучение"),
                ("Расходы за январь 2025 по поставщику Альфа", None),
                ("Расходы за январь 2025 по счёту 123", None),
                ("Расходы по направлениям за январь 2025", None),
                ("Расходы по статье Оплата за январь 2025", None),
                ("Расходы в ООО Бета за январь 2025", None),
                ("Расходы на рекламу за январь 2025", None),
                ("Выплаты зарплаты за январь 2025", None),
            ):
                with self.subTest(mode=mode, question=question):
                    result = await ask(self, mode, question, OUT,
                                       direction=SECOND_DIRECTION if mode == "tools" and supplied else supplied)
                    self.assertEqual(result.status, "needs_clarification", result.message)
                    self.assertIsNone(result.plan)
        for periods in ((JANUARY,), (FEBRUARY, JANUARY)):
            result = await ask(self, "tools", "Сравни расходы за январь 2025 и февраль 2025", OUT, periods=periods)
            self.assertEqual(result.status, "needs_clarification", result.message)
        self.assertFalse(self.reads(MOVEMENTS))

    async def test_wrong_metric_or_ambiguous_request_stops_before_reading_any_register(self):
        for mode in MODES:
            for question, operation in (
                ("Поступления за январь 2025", OUT), ("Выручка за январь 2025", NET),
                ("Долг поставщикам за январь 2025", OUT), ("Бухгалтерские затраты за январь 2025", OUT),
                ("Расходы за январь 2025", NET), ("Чистый денежный поток за январь 2025", OUT),
                ("Поступления и расходы за январь 2025", OUT), ("Остаток денег на сегодня", OUT),
                ("Расходы за январь 2025", "get_cash_receipts_by_direction"),
                ("Расходы за январь 2025", "get_sales_turnovers"),
                ("Чистый денежный поток за январь 2025", "get_customer_balances"),
            ):
                with self.subTest(mode=mode, operation=operation, question=question):
                    direction = (DIRECTION if mode == "tools" else "Разработка ПО") if "receipts" in operation else None
                    result = await ask(self, mode, question, operation, direction=direction)
                    self.assertEqual(result.status, "needs_clarification", result.message)
                    self.assertIsNone(result.plan)
                    self.assertFalse(any(event["event"] == "calculation" for event in result.trace))

    async def test_empty_flow_must_have_unknown_components(self):
        self.movements.clear()
        original = self.service.call

        async def changed(query):
            result = await original(query)
            if query.operation == NET:
                result.data["inflows"] = "0.00"
            return result

        for mode in MODES:
            with self.subTest(mode=mode):
                result = await ask(self, mode, "Чистый денежный поток за январь 2025", NET)
                self.assertEqual(result.status, "completed", result.message)
                self.assertIsNone(result.results[0]["data"]["total"])
                with patch.object(self.service, "call", changed):
                    broken = await ask(self, mode, "Чистый денежный поток за январь 2025", NET)
                self.assertEqual(broken.error["code"], "INVALID_RESULT")

    async def test_inconsistent_components_of_net_flow_are_rejected(self):
        original = self.service.call

        async def changed(query):
            result = await original(query)
            if query.operation == NET:
                result.data["inflows"] = "9999.99"
            return result

        for mode in MODES:
            with self.subTest(mode=mode), patch.object(self.service, "call", changed):
                result = await ask(self, mode, "Чистый денежный поток за январь 2025", NET)
                self.assertEqual(result.status, "failed")
                self.assertEqual(result.error["code"], "INVALID_RESULT")
                self.assertFalse(result.results)


class CashBalanceAgentTests(CashBalanceFixture):
    async def test_bank_or_currency_does_not_turn_into_all_accounts(self):
        for mode in MODES:
            for question in ("Сколько денег осталось на счетах Сбербанка на сегодня?",
                             "Остаток денег на счетах в USD на сегодня",
                             "Остаток денег на счетах банка ВТБ на сегодня",
                             "Остаток денег на всех банковских счетах на сегодня в EUR",
                             "Остаток денег на счетах в банке «Альфа» на сегодня",
                             "Остаток денег на счетах № 123 на сегодня"):
                with self.subTest(mode=mode, question=question):
                    result = await ask(self, mode, question, CASH, spans=("сегодня",))
                    self.assertEqual(result.status, "needs_clarification", result.message)
                    self.assertIsNone(result.plan)
        self.assertFalse(self.cash_paths)

    async def test_cash_balance_uses_signed_bank_accounts_at_the_end_of_day(self):
        self.catalogs[CATALOGS["organization"]][ORG] = "ООО «Демо-Софт»"
        for mode in MODES:
            with self.subTest(mode=mode):
                question = "Сколько денежных средств осталось на конец 31 января 2025 у ООО «Демо-Софт»?"
                result = await ask(self, mode, question, CASH, spans=("конец 31 января 2025",))
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(result.results[0]["arguments"]["as_of"], FEB_START)
                self.assertEqual(result.results[0]["data"]["total"], "85.25")
                self.assertIn("банковским счетам", result.message)
                self.assertNotIn("договорам", result.message)
                self.assertEqual(result.sources[0]["entity"], CASH_BALANCE)
                self.assertTrue(grade(result, Expected(status="completed", source_kind="odata"))["passed"])

    async def test_comparison_dates_and_boundary_followup(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                result = await ask(self, mode, "Сравни остаток денег на 2025-01-01 и 2025-02-01", CASH,
                                   spans=("2025-01-01", "2025-02-01"), points=(JAN_START, FEB_START), chart="bar")
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual([row["arguments"]["as_of"] for row in result.results], [JAN_START, FEB_START])
                self.assertEqual(result.comparisons[0]["delta"], "0.00")
                history = "user: Остаток денег на 31.01.2025"
                result = await ask(self, mode, "А на конец дня?", CASH, history=history, spans=("31.01.2025",))
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(result.results[0]["arguments"]["as_of"], FEB_START)

    async def test_comparison_resolves_each_calendar_boundary(self):
        for mode in MODES:
            for spans, points in (
                (("начало", "конец января 2025"), (JAN_START, FEB_START)),
                (("конец января", "конец февраля 2025"), (FEB_START, "2025-03-01T00:00:00+03:00")),
            ):
                with self.subTest(mode=mode, spans=spans):
                    question = "Сравни остаток денег на " + " и ".join(spans)
                    result = await ask(self, mode, question, CASH, spans=spans, points=points)
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(tuple(row["arguments"]["as_of"] for row in result.results), points)

    async def test_date_correction_keeps_end_of_day_and_all_accounts(self):
        for mode in MODES:
            for question in ("Сколько денег на всех банковских счетах на сегодня?",
                             "Остаток денег на 31.01.2025, точнее на конец дня",
                             "Остаток денег на конец дня 30.01.2025, точнее 31.01.2025"):
                with self.subTest(mode=mode, question=question):
                    result = await ask(self, mode, question, CASH, spans=("31.01.2025",))
                    self.assertEqual(result.status, "completed", result.message)
                    self.assertEqual(result.results[0]["arguments"]["as_of"], FEB_START)

    async def test_unsupported_breakdowns_and_wrong_cutoff_do_not_reach_balance(self):
        for mode in MODES:
            for question in ("Остаток денег по направлению «Разработка ПО» на сегодня",
                             "Остаток денег на валютных счетах на сегодня",
                             "Остаток денег по счёту 123 на сегодня",
                             "Остаток средств по контрагенту Альфа на сегодня",
                             "Остаток денег на сегодня в 15 ч.",
                             "Остаток денег за январь 2025", "Чистый денежный поток за январь 2025",
                             "Долг покупателей на сегодня"):
                with self.subTest(mode=mode, question=question):
                    result = await ask(self, mode, question, CASH)
                    self.assertEqual(result.status, "needs_clarification", result.message)
                    self.assertIsNone(result.plan)
        wrong = await ask(self, "tools", "Остаток денег на конец 01.02.2025", CASH)
        self.assertEqual(wrong.status, "needs_clarification")
        self.assertFalse(self.cash_paths + self.balance_paths + self.supplier_paths)

    async def test_wrong_balance_register_rejected_even_with_correct_total(self):
        original = self.service.call

        async def changed(query):
            result = await original(query)
            if query.operation == CASH:
                result.sources[0]["entity"] = MOVEMENTS
            return result

        for mode in MODES:
            with self.subTest(mode=mode), patch.object(self.service, "call", changed):
                result = await ask(self, mode, "Остаток денег на сегодня", CASH, spans=("сегодня",))
                self.assertEqual(result.status, "failed")
                self.assertEqual(result.error["code"], "INVALID_RESULT")
                self.assertFalse(result.results)
