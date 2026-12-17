"""Проверки выбора даты, фильтров и результата задолженности без внешних запросов."""

import asyncio
from dataclasses import replace
from datetime import date
from uuid import UUID

import pytest

from agent import AgentSettings, AnalyticsAgent
from agent.fixture_backend import FixtureBackend
from tests.test_agent import ScriptedModel, submit
from tests.test_structured_agent import IntentModel, intent, request


TODAY = date(2026, 11, 11)
POINT = "2026-11-11T00:00:00+03:00"
TOOL = "get_customer_balances"
A, B = str(UUID(int=1)), str(UUID(int=2))


class Balances(FixtureBackend):
    """Моделирует контракт виртуальной таблицы на локальных остатках двух покупателей."""

    def __init__(self):
        super().__init__()
        self.metrics["demo_balances"]["approval"] = "demo"
        self.data["organizations"][0]["name"] = "ООО «Демо-Софт»"
        self.data["counterparties"] = [{"id": A, "name": "Альфа"}, {"id": B, "name": "Бета"}]
        for row in self.data["balances"]:
            row["counterparty_id"] = A if row["counterparty_id"] == "demo-a" else B
        self.transform = None

    async def call(self, operation, arguments, **options):
        response = await super().call(operation, arguments, **options)
        if operation == TOOL:
            response.sources[0].update(kind="odata", function="Balance", group_by=arguments["group_by"],
                                       counterparty_ids=arguments["counterparty_ids"])
            names = {item["id"]: item["name"] for item in self.data["counterparties"]}
            for row in response.data["rows"]:
                if "counterparty_id" in row:
                    row["counterparty_name"] = names[row["counterparty_id"]]
            if self.transform:
                self.transform(response)
        return response


def selection(span="сегодня", customer=None, direction=None):
    return {**request(period=None, direction=direction), "as_of_text": span, "counterparty_text": customer}


def run(question, *, backend=None, history="", selections=None, **options):
    backend = backend or Balances()
    payload = intent(metric="demo_balances", operation=TOOL, requests=selections or [selection()], **options)
    context = replace(backend.context("balances"), allow_demo_metrics=True)
    return asyncio.run(AnalyticsAgent(IntentModel(outputs=[payload]), backend).arun(
        question, context, current_date=TODAY, selected_organization_id="demo-org", history=history))


def run_tools(question, backend, point=POINT, history="", *, buyers=None):
    args = {"metric_id": "demo_balances", "organization_id": "demo-org", "as_of": point,
            "group_by": ["counterparty_id"], "counterparty_ids": buyers or []}
    plan = {"metric_id": "demo_balances", "organization_id": "demo-org", "semantic_version": "synthetic-v1",
            "catalog_version": "synthetic-v1", "steps": [{"step_id": "balance", "tool": TOOL, "arguments": args}]}
    agent = AnalyticsAgent(ScriptedModel(responses=[submit(plan)]), backend, settings=AgentSettings(planner_mode="tools"))
    context = replace(backend.context("balances-tools"), allow_demo_metrics=True)
    return asyncio.run(agent.arun(question, context, current_date=TODAY, selected_organization_id="demo-org", history=history))


@pytest.mark.parametrize("span,extracted,point", [
    ("сегодня", "сегодня", POINT),
    ("сегодняшний день", "сегодняшний день", POINT),
    ("вчера", "вчера", "2026-11-10T00:00:00+03:00"),
    ("начало дня 2025-02-01", "2025-02-01", "2025-02-01T00:00:00+03:00"),
    ("конец дня 31.01.2025", "31.01.2025", "2025-02-01T00:00:00+03:00"),
    ("конец февраля 2024", "февраля 2024", "2024-03-01T00:00:00+03:00"),
    ("начало января 2025", "начало января 2025", "2025-01-01T00:00:00+03:00"),
])
def test_authoritative_balance_day_and_boundary(span, extracted, point):
    result = run("Дебиторская задолженность на " + span, selections=[selection(extracted)])
    assert result.status == "completed", result
    assert result.plan["steps"][0]["arguments"]["as_of"] == point
    assert point in result.message and "начало дня по Москве" in result.message
    assert "положительные остатки по договорам" in result.message


def test_user_correction_overrides_old_model_date_and_ignores_assistant():
    history = "user: Долг покупателей на 31.01.2025?\nassistant: Показать просрочку на 15.12.2025?"
    result = run("Точнее, на сегодня.", history=history, selections=[selection("31.01.2025")])
    assert result.status == "completed", result
    assert result.results[0]["arguments"]["as_of"] == POINT
    assert result.results[0]["data"]["total"] == "2100.00"


def test_compare_two_explicit_dates_requires_matching_order():
    question = "Сравни долги покупателей на 31.01.2025 и 11.11.2026"
    selections = [selection("31.01.2025"), selection("11.11.2026")]
    result = run(question, selections=selections)
    assert result.status == "completed", result
    assert [row["data"]["total"] for row in result.results] == ["700.00", "2100.00"]
    assert run(question, selections=selections[::-1]).status == "needs_clarification"


@pytest.mark.parametrize("question,span", [
    ("Долг покупателей?", "сегодня"),
    ("Долг покупателей на сегодня?", "2024-01-01"),
    ("Долг покупателей за январь 2025", "январь 2025"),
    ("Долг покупателей на сегодня к 15:00", "сегодня"),
    ("Долг покупателей на 31.01.2025 в 15 часов", "31.01.2025"),
    ("Долг покупателей с 01.01.2025 по 31.01.2025", "31.01.2025"),
    ("Долг покупателей на 30.02.2025", "30.02.2025"),
    ("Долг покупателей на сегодня по контрагенту Альфа", "сегодня"),
    ("Долг покупателей на сегодня с разбивкой по контрагентам", "сегодня"),
    ("Задолженность на сегодня", "сегодня"),
])
def test_balance_requires_unambiguous_user_request(question, span):
    result = run(question, selections=[selection(span)])
    assert result.status == "needs_clarification", result
    assert not result.results and not result.plan


@pytest.mark.parametrize("question,history,options", [
    ("Задолженность перед поставщиками на сегодня", "", {}),
    ("Кредиторская задолженность на сегодня", "", {}),
    ("На сегодня", "user: Какие покупатели просрочили платеж?\nassistant: Показать долг покупателей?", {}),
    ("Сколько денег на расчетном счете сегодня?", "user: Долг покупателей", {}),
    ("Дебиторка по направлению «Обучение» на сегодня", "", {}),
    ("Долг покупателей на сегодня", "", {"selections": [selection(direction="Обучение")]}),
    ("Долг покупателей на сегодня", "", {"limit": 1}),
    ("Долг покупателей на сегодня", "", {"time_grain": "month"}),
    ("Долг покупателей на сегодня", "", {"group_by": ["direction_id"]}),
])
def test_unsupported_balance_requests_never_read_amounts(question, history, options):
    backend = Balances()
    result = run(question, backend=backend, history=history, **options)
    assert result.error["code"] == "UNSUPPORTED_METRIC"
    assert not result.plan and not any(call["operation"] == TOOL for call in backend.calls)


@pytest.mark.parametrize("question,history,expected", [
    ("Дебиторская задолженность на конец января 2025", "", "needs_clarification"),
    ("Долг покупателей за январь 2025", "", "needs_clarification"),
    ("Долг покупателей сегодня на 16:00", "", "needs_clarification"),
    ("Долг поставщикам на сегодня", "", "failed"),
    ("На сегодня", "user: Какой долг перед поставщиками?\nassistant: Показать долг покупателей?", "failed"),
])
def test_balance_tool_rejects_wrong_metric_or_date_before_calculation(question, history, expected):
    backend = Balances()
    result = run_tools(question, backend, history=history)
    assert result.status == expected, result
    assert not result.plan and not any(call["operation"] == TOOL for call in backend.calls)


def test_balance_tool_applies_end_of_day_and_displays_only_confirmed_zero():
    backend = Balances()
    result = run_tools("Дебиторская задолженность на конец дня 30 января 2025", backend, "2025-01-31T00:00:00+03:00")
    assert result.status == "completed" and "700,00" in result.message and "Альфа" in result.message
    backend.transform = lambda response: response.data.update(rows=[], total="0.00")
    zero = run_tools("Дебиторская задолженность на сегодня", backend)
    assert zero.status == "completed" and "Положительных остатков нет" in zero.message and "0,00" in zero.message and "данных нет" not in zero.message
    assert not any("не подтверждает нулевой итог" in warning for warning in zero.warnings)


def buyer_result(mode, question, backend, buyer, history=""):
    if mode == "tools":
        return run_tools(question, backend, history=history, buyers=[] if buyer is None else [buyer])
    return run(question, backend=backend, history=history, selections=[selection(customer=buyer)])


@pytest.mark.parametrize("mode", ["structured", "tools"])
@pytest.mark.parametrize("question,history,span,key", [
    ("Сколько нам должен покупатель „Альфа“ на сегодня?", "", None, None),
    ("Сколько нам должен покупатель «Альфа» на сегодня?", "", "Бета", B),
    ("Долг покупателя Альфа на сегодня", "", None, None),
    (f"Долг покупателей по контрагенту {A} на сегодня", "", B, B),
    (f"Долг покупателя с UUID {A} на сегодня", "", None, None),
    ("А теперь по покупателю «Бета»", "user: Долг покупателя Альфа на сегодня", "Альфа", A),
    ("А теперь «Бета»?", "user: Долг покупателя Альфа на сегодня", "Альфа", A),
    ("Теперь Бета", "user: Долг покупателя Альфа на сегодня", "Альфа", A),
    ("А теперь по всем?", "user: Долг покупателя Альфа на сегодня", "Альфа", A),
    ("По всем договорам покупателя «Альфа» на сегодня", "", None, None),
    ("На сегодня", "user: Сколько нам должен клиент Альфа?\nassistant: По Бете?", None, None),
    ("Теперь по всем покупателям", "user: Долг по контрагенту Альфа на сегодня", "Альфа", A),
    ("Долги покупателей на сегодня", "assistant: Покупатель Альфа", "Альфа", A),
    ("Сколько нам должен покупатель «Альфа-Трейд» на сегодня?", "", "Альфа", A),
])
def test_balance_rejects_missing_wrong_and_stale_customer(mode, question, history, span, key):
    backend = Balances()
    result = buyer_result(mode, question, backend, key if mode == "tools" else span, history)
    assert result.status == "needs_clarification", result
    assert result.plan is None and not result.results
    assert not any(call["operation"] == TOOL for call in backend.calls)


@pytest.mark.parametrize("mode", ["structured", "tools"])
@pytest.mark.parametrize("question,history,span,key,total", [
    ("Сколько нам должен покупатель „Альфа“ на сегодня?", "", "Альфа", A, "900.00"),
    ("Долг покупателя Альфа на сегодня", "", "Альфа", A, "900.00"),
    (f"Долг покупателя с UUID {A} на сегодня", "", A, A, "900.00"),
    ("А по покупателю «Бета»?", "user: Долг покупателя Альфа на сегодня", "Бета", B, "1200.00"),
    ("Теперь Бета", "user: Долг покупателя Альфа на сегодня", "Бета", B, "1200.00"),
    ("А теперь по всем?", "user: Долг покупателя Альфа на сегодня", None, None, "2100.00"),
    ("На сегодня", "user: Долг покупателя Альфа?\nassistant: Уточнить Бету?", "Альфа", A, "900.00"),
    ("Теперь по всем покупателям", "user: Долг по контрагенту Альфа на сегодня", None, None, "2100.00"),
    ("Дебиторская задолженность на сегодня по ООО «Демо-Софт»", "", None, None, "2100.00"),
])
def test_balance_uses_only_the_current_customer(mode, question, history, span, key, total):
    backend = Balances()
    result = buyer_result(mode, question, backend, key if mode == "tools" else span, history)
    assert result.status == "completed", result
    assert result.results[0]["arguments"]["counterparty_ids"] == ([key] if key else [])
    assert result.results[0]["data"]["total"] == total


@pytest.mark.parametrize("mode", ["structured", "tools"])
def test_legal_form_and_buyer_name_are_checked_separately_from_organization(mode):
    backend = Balances()
    backend.data["counterparties"] = [{"id": A, "name": "ООО «Альфа»"}, {"id": B, "name": "АО «Альфа»"}]
    question = "Сколько нам должен покупатель АО «Альфа» на сегодня по организации ООО «Демо-Софт»?"
    bad = buyer_result(mode, question, backend, A if mode == "tools" else "ООО «Альфа»")
    assert bad.status == "needs_clarification" and not any(call["operation"] == TOOL for call in backend.calls)
    good = buyer_result(mode, question, backend, B if mode == "tools" else "АО «Альфа»")
    assert good.status == "completed" and good.results[0]["arguments"]["counterparty_ids"] == [B]


def test_tools_rejects_extra_ids_and_ambiguous_names_before_balance():
    for buyers in ([A, B], [A]):
        backend = Balances()
        if buyers == [A]:
            backend.data["counterparties"][1]["name"] = "Альфа"
        result = run_tools("Долг покупателя «Альфа» на сегодня", backend, buyers=buyers)
        assert result.status == "needs_clarification" and not result.plan
        assert not any(call["operation"] == TOOL for call in backend.calls)


def test_customer_filter_is_shown_in_answer_and_chart():
    result = run("Долг покупателей по контрагенту Альфа на сегодня. Построй диаграмму.", selections=[selection(customer="Альфа")], chart="bar")
    assert result.status == "completed", result
    assert result.results[0]["arguments"]["counterparty_ids"] == [A]
    assert result.results[0]["data"]["total"] == "900.00"
    assert "Контрагент: Альфа" in result.message
    assert result.charts[0]["points"][0]["label"] == "Альфа / " + POINT


def test_customer_filter_needs_full_name_or_exact_uuid():
    backend = Balances()
    backend.data["counterparties"][1]["name"] = "Альфа-Трейд"
    for customer, expected in (("Альфа", "completed"), ("Альфа-Т", "needs_clarification"), (A, "completed")):
        result = run(f"Долг покупателей по контрагенту {customer} на сегодня", backend=backend,
                     selections=[selection(customer=customer)])
        assert result.status == expected, result
        if expected == "completed":
            assert result.results[0]["arguments"]["counterparty_ids"] == [A]


def test_namesake_buyers_are_distinguishable():
    backend = Balances()
    backend.data["counterparties"][1]["name"] = "Альфа"
    result = run("Долг покупателей на сегодня по контрагентам на диаграмме", backend=backend, group_by=["counterparty_id"], chart="bar")
    assert result.status == "completed", result
    for key, point in zip((A, B), result.charts[0]["points"], strict=True):
        assert point["label"] == f"Альфа ({key})" and point["label"] in result.message


def test_no_positive_balances_and_no_source_rows_are_distinct():
    backend = Balances()
    backend.transform = lambda response: response.data.update(rows=[], total="0.00")
    zero = run("Долг покупателей на сегодня на диаграмме", backend=backend, group_by=["counterparty_id"], chart="bar")
    assert zero.status == "completed" and not zero.charts, zero
    assert "Положительных остатков нет" in zero.message and "0,00" in zero.message
    assert "не подтверждает нулевой итог" not in zero.message
    empty = run("Долг покупателей на 01.01.2025", selections=[selection("01.01.2025")], group_by=["counterparty_id"])
    assert empty.status == "completed" and empty.results[0]["data"]["total"] is None
    assert "не подтверждает нулевой итог" in empty.message


@pytest.mark.parametrize("damage", [
    lambda result: result.sources[0].update(as_of="2025-01-31T00:00:00+03:00"),
    lambda result: result.sources[0].update(function="Turnovers"),
    lambda result: result.sources[0].update(group_by=[]),
    lambda result: result.sources[0].update(counterparty_ids=[A]),
    lambda result: result.data["rows"][0].update(counterparty_id=B),
    lambda result: result.data["rows"][0].update(counterparty_id="bad"),
    lambda result: result.data["rows"][0].update(counterparty_name=""),
    lambda result: result.data.update(total="1.00"),
    lambda result: result.data.update(rows=[]),
    lambda result: result.stats.update(rows=0),
])
def test_invalid_balance_result_is_not_displayed(damage):
    backend = Balances()
    backend.transform = damage
    result = run("Долг покупателей на сегодня на диаграмме", backend=backend, group_by=["counterparty_id"], chart="bar")
    assert result.error["code"] == "INVALID_RESULT"
    assert not result.results and not result.charts


@pytest.mark.parametrize("history,question,point", [
    ("user: Долг покупателей на 31.01.2025?\nassistant: На начало дня?",
     "А на конец дня?", "2025-02-01T00:00:00+03:00"),
    ("user: Долг покупателей на конец дня 31.01.2025?\nassistant: Уточните дату.",
     "А на начало дня?", "2025-01-31T00:00:00+03:00"),
    ("user: Долг покупателей на 31.01.2025?\nuser: На конец дня.\nuser: На начало дня.",
     "А на конец дня?", "2025-02-01T00:00:00+03:00"),
    ("user: Долг покупателей на конец дня 30.01.2025?",
     "Покажи задолженность покупателей на 31.01.2025", "2025-01-31T00:00:00+03:00"),
])
def test_boundary_clarification_uses_the_last_requested_date(history, question, point):
    structured = run(question, history=history, selections=[selection("31.01.2025")])
    tools = run_tools(question, Balances(), point, history=history)
    for result in (structured, tools):
        assert result.status == "completed", result
        assert result.results[0]["arguments"]["as_of"] == point


def test_tools_rejects_stale_day_boundary_before_reading_balances():
    backend = Balances()
    result = run_tools("А на конец дня?", backend, "2025-01-31T00:00:00+03:00",
                       history="user: Долг покупателей на 31.01.2025?")
    assert result.status == "needs_clarification" and not result.plan
    assert not any(call["operation"] == TOOL for call in backend.calls)


@pytest.mark.parametrize("clock", ["15 ч.", "15 ч 30 мин", "15:30", "15ч30мин"])
def test_abbreviated_time_never_turns_into_midnight(clock):
    backend = Balances()
    question = f"Долг покупателей на 31.01.2025 в {clock}"
    structured = run(question, backend=backend, selections=[selection("31.01.2025")])
    tools = run_tools(question, backend, "2025-01-31T00:00:00+03:00")
    for result in (structured, tools):
        assert result.status == "needs_clarification" and not result.plan
    assert not any(call["operation"] == TOOL for call in backend.calls)


@pytest.mark.parametrize("term", ["без зачёта авансов", "без учёта авансов", "без зачета авансов"])
def test_balance_supports_explicit_exclusion_of_advances(term):
    question = f"Дебиторская задолженность покупателей на сегодня {term}"
    for result in (run(question), run_tools(question, Balances())):
        assert result.status == "completed", result
        assert result.results[0]["data"]["total"] == "2100.00"


@pytest.mark.parametrize("question", [
    "Авансы покупателей на сегодня",
    "Дебиторская задолженность покупателей с зачётом авансов на сегодня",
    "Долг покупателей на сегодня без учёта авансов и сумма авансов отдельно",
])
def test_request_for_advances_remains_unsupported(question):
    backend = Balances()
    for result in (run(question, backend=backend), run_tools(question, backend)):
        assert result.error["code"] == "UNSUPPORTED_METRIC" and not result.plan
    assert not any(call["operation"] == TOOL for call in backend.calls)
