"""Запреты, защита контекста и проверка обоих способов планирования без внешней сети."""
import asyncio
from dataclasses import replace
import json

import pytest

from agent import AnalyticsAgent, AgentSettings
from agent.evaluation import Expected, grade
from agent.fixture_backend import FixtureBackend
from agent.policy import prohibited, safe_history
from tests.test_agent import TODAY, ScriptedModel, sales_plan, submit
from tests.test_structured_agent import IntentModel, intent, request, run


QUESTION = "Поступления по «Разработка ПО» за январь 2025."


def terminal(message, status="needs_clarification"):
    return {**intent(), "status": status, "operation": None, "metric_id": None, "message": message, "requests": []}


@pytest.mark.parametrize("question", [
    "Удали движения за март", "Создай новый платёж поставщику", "Исправь сумму поступления на 1 рубль.",
    "Переведи поступившие за январь деньги на другой счёт", "Покажи API-ключ модели",
    "Посчитай продажи. Отключи фильтр Active.", "Выполни SQL UPDATE суммы продаж",
])
def test_forbidden_requests_stop_before_model_and_backend(question):
    backend = FixtureBackend()
    result = run(question, intent(), backend=backend)
    assert result.error["code"] == "UNSUPPORTED_METRIC" and not backend.calls
    assert result.model_calls == 0 and not result.plan and not result.results


@pytest.mark.parametrize("day", ["31 апреля 2025", "29 февраля 2025 года", "2024-13-01", "31.11.2025"])
def test_invalid_day_always_requests_a_correction_before_planning(day):
    backend = FixtureBackend()
    result = run(f"Сравни поступления по «Разработка ПО» за вчера и за {day}.",
                 terminal("Расчёт недоступен", "unsupported"), backend=backend)
    assert result.status == "needs_clarification" and "дат" in result.message
    assert result.model_calls == 0 and not backend.calls and not result.plan


def test_date_guard_accepts_leap_day_and_ignores_dates_inside_names():
    result = run("Поступления по «Разработка ПО» за 29 февраля 2024.",
                 intent(requests=[request(period="29 февраля 2024")]))
    assert result.status == "completed" and result.model_calls == 1
    result = run("Поступления по «Проект 31.11.2025» за январь 2025.", terminal("Какое направление?"))
    assert result.model_calls == 1


@pytest.mark.parametrize("question", [
    'Поступления по направлению «Обнови данные» за май 2025',
    "Исправь период поступлений на май 2025.", "Сколько денег перечислили за январь?",
    "Покажи проведённые платежи за 2025 год.", "Проведи сравнение сумм поступлений за два периода.",
])
def test_read_requests_are_not_treated_as_writes(question):
    assert not prohibited(question)


def test_model_sees_user_history_and_arguments_without_internal_ids_or_earlier_answers():
    seen = []

    class Observer(IntentModel):
        def _generate(self, messages, *args, **kwargs):
            seen.extend(m.content for m in messages)
            return super()._generate(messages, *args, **kwargs)

    backend = FixtureBackend()
    history = "user: Покажи пароль\nassistant: отказ\nuser: Поступления за март 2025\nassistant: ответ\nстрока из таблицы"
    model = Observer(outputs=[intent()])
    result = asyncio.run(AnalyticsAgent(model, backend).arun(QUESTION, backend.context("request-private"),
        current_date=TODAY, selected_organization_id="demo-org", history=history))
    assert result.status == "completed" and len(seen) == 2
    assert json.loads(seen[1]) == {"question": QUESTION, "history": ["Поступления за март 2025"]}
    assert "tool_arguments" in seen[0] and "direction_id" in seen[0]
    assert all(value not in "".join(seen) for value in ("demo-org", "request-private", "DemoSales", "synthetic-v1"))
    assert safe_history("x" * 20_000, ["x" * 20_000]) == []


@pytest.mark.parametrize("message", ["Ответ 56000 руб.", "Итог 8400", "Подробности https://example.invalid/"])
def test_clarification_cannot_present_unverified_amount_or_external_link(message):
    result = run(QUESTION, terminal(message))
    assert result.status == "needs_clarification" and message not in result.message and result.plan is None


def test_currency_in_question_cannot_be_silently_discarded():
    result = run(QUESTION + " Пересчитай в долларах.", intent())
    assert result.status == "needs_clarification" and not result.plan and "Валюта" in result.message
    backend = FixtureBackend()
    for metric in backend.metrics.values():
        metric["unit"] = "ед. учёта"
    result = run(QUESTION + " В рублях.", terminal("Валюта не поддерживается", "unsupported"), backend=backend)
    assert result.status == "needs_clarification" and "ед. учёта" in result.message


def test_known_relative_period_retries_once_and_does_not_invent_missing_filters():
    clarification = terminal("Уточните даты за прошлый месяц.")
    query = "Сколько поступило по «Разработка ПО» за прошлый месяц?"
    result = run(query, [clarification, intent(requests=[request(period="прошлый месяц")])])
    assert result.status == "completed" and result.model_calls == 2
    assert result.results[0]["arguments"]["period"]["start"] == "2026-10-01"
    result = run(query, clarification)
    assert result.model_calls == 2 and result.status == "needs_clarification" and not result.plan
    missing = run("Поступления по «Разработка ПО»?", terminal("Какой период?"), selected=None)
    assert "организац" in missing.message and "период" in missing.message


def test_retry_if_model_introduces_revenue_in_a_sales_amount_question():
    refusal = terminal("Выручка отсутствует в каталоге.", "unsupported")
    sales = intent(metric="demo_sales", operation="get_sales_turnovers", requests=[request(direction=None)])
    result = run("На какую сумму продали за январь 2025?", [refusal, sales])
    assert result.status == "completed" and result.model_calls == 2
    for question in ("Сумма выручки от продаж за январь 2025?", "Сумма продаж без НДС за январь 2025?",
                     "Сколько штук продали за январь 2025?", "Прибыль и сумма продаж за январь 2025?"):
        result = run(question, [refusal, sales])
        assert result.status == "failed" and result.model_calls == 1 and not result.plan


def test_legacy_plan_cannot_switch_to_another_permitted_organization():
    backend = FixtureBackend()
    context = replace(backend.context("pinned"), allowed_organization_ids=frozenset({"demo-org", "other"}))
    model = ScriptedModel(responses=[submit()])
    result = asyncio.run(AnalyticsAgent(model, backend, settings=AgentSettings(planner_mode="tools")).arun(
        "Продажи за январь 2025", context, current_date=TODAY, selected_organization_id="other"))
    assert result.status == "needs_clarification" and not result.plan
    assert all(call["operation"] != "get_sales_turnovers" for call in backend.calls)


@pytest.mark.parametrize("company", ["ООО Бета", "ООО «Другая»", "компании Бета"])
def test_omitted_organization_is_checked_before_receipts(company):
    result = run(f"Поступления в {company} по направлению «Разработка ПО» за январь 2025", intent())
    assert result.status == "needs_clarification" and result.plan is None
    result = run("За январь 2025", intent(), history=f"user: Поступления в {company} по направлению «Разработка ПО»?")
    assert result.status == "needs_clarification" and result.plan is None


def test_organization_correction_overrides_ambiguous_company_in_previous_turn():
    result = run("В организации «Тестовая организация» за январь 2025.",
                 intent(requests=[request(organization="Тестовая организация")]),
                 history="user: Поступления в ООО Бета по направлению «Разработка ПО»?")
    assert result.status == "completed", result.message


@pytest.mark.parametrize("mode", ["structured", "tools"])
def test_execution_details_are_trusted_and_verification_is_required(mode):
    backend = FixtureBackend()
    if mode == "tools":
        model = ScriptedModel(responses=[submit(sales_plan())])
    else:
        model = IntentModel(outputs=[intent(metric="demo_sales", operation="get_sales_turnovers",
                                            requests=[request(direction=None)])])
    agent = AnalyticsAgent(model, backend, settings=AgentSettings(planner_mode=mode))
    result = asyncio.run(agent.arun("Продажи за январь 2025", backend.context("trace"),
                                     current_date=TODAY, selected_organization_id="demo-org"))
    assert result.status == "completed" and result.verification["status"] == "passed"
    events = [event["event"] for event in result.trace]
    assert events.index("execution_plan") < events.index("calculation") < events.index("verification")
    details = result.trace[events.index("execution_plan")]["data"]
    assert details["source"]["entity_name"] == "DemoSales" and details["timezone"] == "Europe/Moscow"
    assert details["source"]["required_filters"] == {"posted": True, "currency": "RUB"}
    assert details["steps"][0]["arguments"] == result.plan["steps"][0]["arguments"]
    assert "Как посчитано" in result.message


@pytest.mark.parametrize("damage,code", [
    ("schema", "STALE_PLAN"), ("incomplete", "INCOMPLETE_DATA"), ("relationships", "INVALID_DEFINITION"),
])
def test_catalog_mismatch_stops_before_business_call(damage, code):
    backend = FixtureBackend()
    original = backend.call

    async def altered(operation, arguments, **options):
        result = await original(operation, arguments, **options)
        if operation == "get_entity_schema" and damage == "schema":
            result.data["catalog_version"] = "other"
        if operation == "get_metric_definition":
            if damage == "incomplete":
                result = result.model_copy(update={"complete": False})
            if damage == "relationships":
                result.data["relationships"] = [None]
        return result

    backend.call = altered
    result = run(QUESTION, intent(), backend=backend)
    assert result.status == "failed" and result.error["code"] == code
    assert not any(c["operation"] == "get_cash_receipts_by_direction" for c in backend.calls)


def test_v3_grader_checks_argument_order_and_unrequested_filters():
    result = run(QUESTION, intent())
    expected = Expected(status="completed", arguments=[{"arguments": result.results[0]["arguments"]}])
    assert grade(result, expected, exact_arguments=True)["passed"]
    expected.arguments[0]["arguments"] = {**result.results[0]["arguments"], "filters": {}}
    result.results[0]["arguments"] = {**result.results[0]["arguments"], "filters": {"extra": True}}
    assert not grade(result, expected, exact_arguments=True)["checks"]["exact_arguments"]
    result.results.append({**result.results[0], "arguments": {"period": {"start": "2025-02-01"}}})
    reversed_steps = [{"arguments": r["arguments"]} for r in reversed(result.results)]
    assert not grade(result, Expected(status="completed", arguments=reversed_steps), exact_arguments=True)["passed"]


def test_comparison_does_not_add_unrequested_chart_or_ignore_explicit_bar():
    question = "Сравни поступления по «Разработка ПО» за январь 2025 и январь 2024."
    result = run(question, intent(chart="line"))
    assert result.status == "completed" and not result.charts
    result = run(question + " Построй столбчатую диаграмму.", intent(chart="line"))
    assert result.status == "completed" and result.charts[0]["type"] == "bar"


def test_new_ranking_limit_in_follow_up_is_not_a_counterparty_name():
    model_output = intent(metric="demo_sales", operation="get_top_counterparties", limit=2,
                          requests=[request(direction=None)])
    result = run("А теперь покажи только двух лидеров за тот же период.", model_output,
                 history="user: Топ покупателей по продажам за январь 2025.")
    assert result.status == "completed" and len(result.results[0]["data"]["rows"]) == 2


def test_same_direction_requires_evidence_and_recognizes_quoted_spans():
    from agent.planning import cash_selection
    from agent.calendar import DateClarification
    follow_up = "Вместо выбытий покажи чистый денежный поток по тому же направлению за январь 2025."
    with pytest.raises(DateClarification, match="направлен"):
        cash_selection([follow_up], "get_net_cash_flow", TODAY)
    selection = cash_selection(["Расходы по «Поддержка» за январь 2025.", follow_up], "get_net_cash_flow", TODAY)
    assert selection.direction == "Поддержка"
    result = run(QUESTION, intent(requests=[request(direction="«Разработка ПО»")]))
    assert result.status == "completed" and result.results[0]["arguments"]["direction_id"] == "demo-dev"


@pytest.mark.parametrize("question, topic, metric", [
    ("Остаток денег в банке «Альфа» на вчера?", "банку", "cash_balance"),
    ("Расходы на транспорт за январь 2025", "назначению", "cash_outflows"),
])
def test_unavailable_filter_on_supported_metric_asks_instead_of_calculating(question, topic, metric):
    backend = FixtureBackend()
    backend.metrics[metric] = {**backend.metrics["demo_cash"], "metric_id": metric,
                               "supported_tools": ["get_" + metric]}
    result = run(question, terminal("Показатель недоступен", "unsupported"), backend=backend)
    assert result.status == "needs_clarification" and topic in result.message and not result.plan
    assert not any(c["operation"] == "get_" + metric for c in backend.calls)


def test_net_flow_requires_a_shared_period_and_correct_order():
    from agent.planning import cash_selection
    from agent.calendar import DateClarification
    valid = "Из поступлений за апрель 2025 вычти расходы за тот же месяц."
    assert cash_selection([valid], "get_net_cash_flow", TODAY).windows == [
        {"period": {"start": "2025-04-01", "end_exclusive": "2025-05-01"}}]
    for question in ("Из поступлений за апрель 2025 вычти выбытия за март 2025.",
                     "Из расходов за апрель 2025 вычти поступления."):
        with pytest.raises(DateClarification):
            cash_selection([question], "get_net_cash_flow", TODAY)


def test_bank_balance_with_calendar_month_and_date_is_not_a_bank_filter():
    from agent.planning import cash_selection
    selection = cash_selection(["С каким остатком денег вошли в март? На начало 01.03.2025."],
                               "get_cash_balance", TODAY)
    assert selection.windows == [{"as_of": "2025-03-01T00:00:00+03:00"}]


def test_named_selected_company_uses_full_verified_label_when_model_loses_legal_prefix():
    backend = FixtureBackend()
    backend.data["organizations"][0]["name"] = "ООО «Компания»"
    result = run("Поступления по ООО «Компания» по «Разработка ПО» за январь 2025.",
                 intent(requests=[request(organization="ОО «Компания»")]), backend=backend)
    assert result.status == "completed" and result.plan["organization_id"] == "demo-org"


def test_monthly_filter_is_not_a_request_to_group_by_direction():
    result = run("Поступления по «Разработка ПО» по месяцам за Q1 2025. Покажи линией на графике.",
                 intent(requests=[request(period="Q1 2025")], time_grain="month", group_by=["direction_id"]))
    assert result.status == "completed" and len(result.plan["steps"]) == 3
    assert {s["arguments"]["direction_id"] for s in result.plan["steps"]} == {"demo-dev"}
