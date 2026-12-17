import asyncio
import json
from dataclasses import replace
from datetime import date

import pytest
import httpx
from unittest.mock import patch
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr

from agent import AnalyticsAgent, AgentSettings
from agent.calendar import DateClarification, resolve_period
from agent.evaluation import Expected, grade
from agent.fixture_backend import FixtureBackend
from agent.providers import create_qwen_model
from tools import BackendError


TODAY = date(2026, 11, 16)


def request(period="январь 2025", direction="Разработка ПО", organization=None):
    return {"organization_text": organization, "direction_text": direction, "counterparty_text": None,
            "period_text": period, "as_of_text": None}


def intent(*, requests=None, chart=None, operation="get_cash_receipts_by_direction", metric="demo_cash", **kwargs):
    return {"status": "query", "message": "", "metric_id": metric, "operation": operation,
            "requests": requests or [request()], "group_by": [], "limit": None,
            "time_grain": "none", "chart": chart, "currency": None, **kwargs}


class IntentModel(BaseChatModel):
    outputs: list[dict | str]
    _cursor: int = PrivateAttr(default=0)
    @property
    def _llm_type(self):
        return "controlled-intent-test"
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        assert kwargs["response_format"]["type"] == "json_schema"
        output = self.outputs[min(self._cursor, len(self.outputs)-1)]
        self._cursor += 1
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content=output if isinstance(output, str) else json.dumps(output),
            usage_metadata={"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
            response_metadata={"cost": 0.00001}))])


def run(question, output, *, selected="demo-org", history="", backend=None):
    backend = backend or FixtureBackend()
    model = IntentModel(outputs=output if isinstance(output, list) else [output])
    return asyncio.run(AnalyticsAgent(model, backend).arun(question, backend.context("structured-test"),
        current_date=TODAY, selected_organization_id=selected, history=history))


@pytest.mark.parametrize("text,start,end", [
    ("31 января 2025", "2025-01-31", "2025-02-01"),
    ("31.01.2025", "2025-01-31", "2025-02-01"),
    ("с 15 по 20 января 2025 включительно", "2025-01-15", "2025-01-21"),
    ("за 1–15 марта 2025", "2025-03-01", "2025-03-16"),
    ("16 - 31 декабря 2025", "2025-12-16", "2026-01-01"),
    ("28—29 февраля 2024", "2024-02-28", "2024-03-01"),
    ("1‑2 мая 2025", "2025-05-01", "2025-05-03"),
    ("2025-01-31", "2025-01-31", "2025-02-01"),
    ("с 15.01.2025 по 20.01.2025", "2025-01-15", "2025-01-21"),
    ("с 2025-01-15 до 2025-01-21", "2025-01-15", "2025-01-21"),
    ("Поступления с 1 января по 31 марта 2025 включительно", "2025-01-01", "2025-04-01"),
    ("Поступления за 2025 год", "2025-01-01", "2026-01-01"),
    ("первый квартал 2025", "2025-01-01", "2025-04-01"),
    ("Q1 2025", "2025-01-01", "2025-04-01"),
    ("прошлый месяц", "2026-10-01", "2026-11-01"),
    ("текущий месяц", "2026-11-01", "2026-11-17"),
    ("предыдущий календарный квартал", "2026-07-01", "2026-10-01"),
    ("последние 30 календарных дней, включая сегодня", "2026-10-18", "2026-11-17"),
    ("вчера", "2026-11-15", "2026-11-16"),
    ("сегодня", "2026-11-16", "2026-11-17"),
])
def test_calendar_is_computed_by_code(text, start, end):
    assert resolve_period(text, TODAY) == [{"start": start, "end_exclusive": end}]


@pytest.mark.parametrize("text,start,end", [
    ("Расходы с 1 января 2025 до сегодняшнего дня", "2025-01-01", "2025-02-01"),
    ("Расходы с 1 января 2025 г. до сегодняшнего дня", "2025-01-01", "2025-02-01"),
    ("Расходы с 01.01.2025 по сегодняшний день", "2025-01-01", "2025-02-02"),
    ("Расходы 01.01.2025 по сегодняшний день", "2025-01-01", "2025-02-02"),
    ("Расходы c 1 января 2025 по сегодняшний день", "2025-01-01", "2025-02-02"),
    ("от 2025-01-03 до сегодня включительно", "2025-01-03", "2025-02-02"),
    ("с 1 января 2025 по вчера", "2025-01-01", "2025-02-01"),
    ("с позавчера до вчерашнего дня", "2025-01-30", "2025-01-31"),
    ("со вчерашнего дня до 03.02.2025", "2025-01-31", "2025-02-03"),
    ("Расходы с января до марта 2025 года", "2025-01-01", "2025-03-01"),
    ("с января по март 2025", "2025-01-01", "2025-04-01"),
    ("с декабря 2024 года по февраль 2025 года", "2024-12-01", "2025-03-01"),
    ("С января 2025 до марта включительно по направлению «Разработка ПО»", "2025-01-01", "2025-04-01"),
    ("Расходы с 2025-01-01 по 01.02.2025, не включая дату окончания", "2025-01-01", "2025-02-01"),
])
def test_calendar_resolves_both_range_endpoints(text, start, end):
    assert resolve_period(text, date(2025, 2, 1)) == [{"start": start, "end_exclusive": end}]


@pytest.mark.parametrize("text", [
    "с 1 января до сегодняшнего дня", "с января до марта", "с марта до января 2025",
    "с 1 января 2025 до закрытия проекта", "с даты договора до вчерашнего дня",
    "с 1 января 2025", "Расходы до сегодняшнего дня",
    "с 30 февраля 2025 до сегодняшнего дня", "с 01.01.2025 по", "с 5 февраля 2025 до сегодня",
    "31–1 марта 2025", "28-29 февраля 2025", "0–15 января 2025", "1—15 января",
])
def test_unresolved_range_never_becomes_a_single_day_or_month(text):
    with pytest.raises(DateClarification):
        resolve_period(text, date(2025, 2, 1))


def test_calendar_compares_ranges_without_losing_a_boundary():
    question = "Сравни расходы с 1 января 2025 до сегодня и с ноября до декабря 2024"
    assert resolve_period(question, date(2025, 2, 1)) == [
        {"start": "2025-01-01", "end_exclusive": "2025-02-01"},
        {"start": "2024-11-01", "end_exclusive": "2024-12-01"},
    ]


def test_comparison_preserves_both_halves_of_month_in_executed_plan():
    question = ("Сравни поступления по направлению «Разработка ПО» за 1–15 марта 2025 "
                "и за 16–31 марта 2025. Покажи обе суммы и первую минус вторую.")
    result = run(question, intent(requests=[request("1–15 марта 2025"), request("16–31 марта 2025")]))
    assert result.status == "completed"
    assert [step["arguments"]["period"] for step in result.plan["steps"]] == [
        {"start": "2025-03-01", "end_exclusive": "2025-03-16"},
        {"start": "2025-03-16", "end_exclusive": "2025-04-01"},
    ]


@pytest.mark.parametrize("text", ["30 февраля 2025", "с 20.01.2025 по 15.01.2025", "январь", "последнее время"])
def test_calendar_does_not_invent_invalid_or_missing_dates(text):
    with pytest.raises(DateClarification):
        resolve_period(text, TODAY)


def test_previous_month_crosses_year_and_comparison_preserves_order():
    assert resolve_period("прошлый месяц", date(2025, 1, 15))[0] == {"start": "2024-12-01", "end_exclusive": "2025-01-01"}
    periods = resolve_period("февраль 2025 и январь 2025", TODAY)
    assert [p["start"] for p in periods] == ["2025-02-01", "2025-01-01"]


def test_one_model_call_creates_checked_plan_and_human_answer():
    result = run('Поступления по «Разработка ПО» за январь 2025.', intent())
    assert result.status == "completed", result
    assert result.results[0]["data"]["total"] == "6000.30"
    assert result.model_calls == 1 and result.cost_usd == "0.00001"
    assert result.verification["status"] == "passed"
    assert "Тестовая организация" in result.message and "Разработка ПО" in result.message


def test_comparison_does_not_drop_absolute_period_after_relative_period():
    assert resolve_period("Сравни прошлый месяц и январь 2025", TODAY) == [
        {"start": "2026-10-01", "end_exclusive": "2026-11-01"},
        {"start": "2025-01-01", "end_exclusive": "2025-02-01"}]


def test_full_question_prevents_month_in_place_of_one_day():
    result = run('Поступления по «Разработка ПО» за 31 января 2025.', intent())
    assert result.status == "completed", result
    assert result.plan["steps"][0]["arguments"]["period"]["start"] == "2025-01-31"
    assert result.results[0]["data"]["total"] is None


@pytest.mark.parametrize("question,payload,selected,topic", [
    ('Поступления по «Разработка ПО».', intent(requests=[request(period=None)]), "demo-org", "период"),
    ('Поступления за январь 2025.', intent(requests=[request(direction=None)]), "demo-org", "направлен"),
    ('Поступления по «Разработка ПО» за январь 2025.', intent(), None, "организац"),
    ('Поступления по «Разработка ПО» за 30 февраля 2025.', intent(), "demo-org", "дат"),
])
def test_required_parameters_are_not_invented(question, payload, selected, topic):
    result = run(question, payload, selected=selected)
    assert result.status == "needs_clarification", result
    assert topic in result.message.casefold()
    assert result.plan is None and not result.results


def test_hallucinated_direction_span_is_rejected():
    result = run('Поступления за январь 2025.', intent())
    assert result.status == "needs_clarification" and not result.results


def test_schema_repair_is_bounded_and_cost_is_counted():
    good = intent()
    result = run('Поступления по «Разработка ПО» за январь 2025.', ['broken', good])
    assert result.status == "completed" and result.model_calls == 2
    bad = run('Поступления по «Разработка ПО» за январь 2025.', ['broken'])
    assert bad.error["code"] == "MODEL_PROTOCOL" and bad.model_calls == 2


def test_unknown_operation_stops_without_search_loops():
    result = run('Какая выручка за январь 2025?', intent(metric="revenue", operation="get_sales_turnovers"))
    assert result.error["code"] == "UNSUPPORTED_METRIC"
    assert result.model_calls == 1 and not result.results


def test_inflected_direction_and_user_history_correction():
    payload = intent(requests=[request(period="февраль 2025", direction="разработке ПО")])
    result = run('Нет, за февраль 2025.', payload,
                 history='Пользователь: Поступления по разработке ПО за январь 2025.\nАссистент: Уточните период.')
    assert result.status == "completed", result
    assert result.plan["steps"][0]["arguments"]["period"]["start"] == "2025-02-01"


def test_bar_chart_values_are_bound_to_verified_results():
    result = run('Поступления по «Разработка ПО» за январь 2025 на столбчатой диаграмме.', intent(chart="bar"))
    assert result.status == "completed", result
    assert result.charts[0]["points"][0]["value"] == "6000.30"
    assert result.charts[0]["source_steps"] == [result.results[0]["step_id"]]
    empty = run('Поступления по «Разработка ПО» за прошлый месяц на графике.',
                intent(chart="line", requests=[request(period="прошлый месяц")]))
    assert empty.status == "completed" and not empty.charts
    assert any("График не построен" in warning for warning in empty.warnings)


def test_disagreement_between_table_and_total_is_not_exposed():
    backend = FixtureBackend()
    original = backend.call
    async def corrupted(operation, *args, **kwargs):
        result = await original(operation, *args, **kwargs)
        if operation == "get_cash_receipts_by_direction":
            result.data["total"] = "999.99"
        return result
    backend.call = corrupted
    result = run('Поступления по «Разработка ПО» за январь 2025.', intent(), backend=backend)
    assert result.error["code"] == "INVALID_RESULT" and not result.results and not result.charts


def test_assistant_history_cannot_establish_missing_parameters():
    result = run('За январь 2025.', intent(), history='Ассистент: Направление Разработка ПО.')
    assert result.status == "needs_clarification" and not result.results


def test_native_provider_sends_json_schema_without_executable_tools():
    calls = []
    def upstream(req):
        body = json.loads(req.content)
        calls.append(body)
        assert body["response_format"]["json_schema"]["strict"] is True
        assert not body.get("tools")
        return httpx.Response(200, json={"id": "test-schema", "object": "chat.completion", "created": 1730000000, "system_fingerprint": None, "model": "qwen/qwen3.8-27b",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(intent())}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20, "cost": 0.00001}})
    async def check():
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "unit-test-only"}):
            model = create_qwen_model()
        backend = FixtureBackend()
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            model.client.sdk_configuration.async_client = client
            result = await AnalyticsAgent(model, backend).arun('Поступления по «Разработка ПО» за январь 2025.',
                backend.context("native-schema"), current_date=TODAY, selected_organization_id="demo-org")
        assert result.status == "completed", result
        assert len(calls) == 1 and result.usage["total_tokens"] == 20
        assert "unit-test-only" not in result.model_dump_json()
    asyncio.run(check())


def test_source_scope_is_verified_independently_of_returned_total():
    backend = FixtureBackend()
    original = backend.call
    async def wrong_source(operation, *args, **kwargs):
        result = await original(operation, *args, **kwargs)
        if operation == "get_cash_receipts_by_direction":
            result.sources[0]["organization_id"] = "other-company"
        return result
    backend.call = wrong_source
    result = run('Поступления по «Разработка ПО» за январь 2025.', intent(), backend=backend)
    assert result.error["code"] == "INVALID_RESULT" and not result.results


@pytest.mark.parametrize("corruption", ["data", "row", "unit", "entity", "filters", "version", "missing_direction"])
def test_invalid_backend_result_never_becomes_a_verified_answer(corruption):
    backend = FixtureBackend()
    original = backend.call
    async def corrupted(operation, *args, **kwargs):
        result = await original(operation, *args, **kwargs)
        if operation == "get_cash_receipts_by_direction":
            if corruption == "data":
                return result.model_copy(update={"data": ["not-a-table"]})
            elif corruption == "row":
                result.data["rows"] = ["not-a-row"]
            elif corruption == "unit":
                result.data["unit"] = "USD"
            elif corruption == "entity":
                result.sources[0]["entity"] = "OtherRegister"
            elif corruption == "filters":
                result.sources[0]["mandatory_filters"] = {}
            elif corruption == "version":
                result.sources[0]["catalog_version"] = "old-version"
            else:
                result.sources[0].pop("direction_id")
        return result
    backend.call = corrupted
    result = run('Поступления по «Разработка ПО» за январь 2025 на диаграмме.', intent(chart="bar"), backend=backend)
    assert result.error["code"] == "INVALID_RESULT"
    assert not result.results and not result.charts and not result.verification


def test_top_n_verification_does_not_claim_subset_sum_equals_total():
    result = run('Топ 1 контрагентов по продажам за январь 2025.',
                 intent(operation="get_top_counterparties", metric="demo_sales", limit=1,
                        requests=[request(direction=None)]))
    assert result.status == "completed", result
    assert result.verification["checks"]["table_totals"] is None
    assert result.verification["checks"]["ranking_is_subset"] is True
    assert "список ограничен" in result.message
    assert "Оборот по всей выборке: **4 000,00 RUB**" in result.message
    assert "| 1 | Контрагент Б | 2 500,20 |" in result.message


def test_sales_filter_names_and_values_reach_plan_answer_and_chart():
    selection = {**request(), "counterparty_text": "Контрагент А"}
    result = run("Продажи Контрагент А по направлению Разработка ПО за январь 2025 на графике.",
                 intent(operation="get_sales_turnovers", metric="demo_sales", requests=[selection], chart="bar"))
    assert result.status == "completed", result
    filters = {"direction_id": "demo-dev", "counterparty_id": "demo-a"}
    assert result.plan["steps"][0]["arguments"]["filters"] == filters
    assert result.sources[0]["filters"] == filters
    assert "Направление: Разработка ПО" in result.message and "Контрагент: Контрагент А" in result.message
    point = result.charts[0]["points"][0]
    assert point["label"] == "Разработка ПО / Контрагент А / 01.01.2025 - 31.01.2025"
    assert point["value"] == "1499.80"


def test_single_sales_group_keeps_both_dimensions_and_names_in_requested_order():
    backend = FixtureBackend()
    original = backend.call

    async def grouped(operation, arguments, **kwargs):
        result = await original(operation, arguments, **kwargs)
        if operation == "get_sales_turnovers":
            result.sources[0].update(kind="odata", group_by=arguments["group_by"])
            result.data["rows"][0].update(direction_name="Разработка ПО", counterparty_name="Контрагент А")
        return result

    backend.call = grouped
    result = run("Продажи за январь 2025 по Разработка ПО в разрезе направлений и контрагентов на графике.",
                 intent(operation="get_sales_turnovers", metric="demo_sales",
                        group_by=["direction_id", "counterparty_id"], chart="bar"), backend=backend)
    assert result.status == "completed", result
    assert "| Разработка ПО / Контрагент А | 1 499,80 |" in result.message
    assert result.charts[0]["points"][0]["label"] == "Разработка ПО / Контрагент А"


def test_top_comparison_labels_each_period_and_uses_full_turnovers():
    result = run("Сравни топ-1 по продажам за январь 2025 и январь 2024 на диаграмме.",
                 intent(operation="get_top_counterparties", metric="demo_sales", limit=1, chart="bar",
                        requests=[request(direction=None)], group_by=["counterparty_id"]))
    assert result.status == "completed", result
    assert all("group_by" not in step["arguments"] for step in result.plan["steps"])
    assert result.comparisons[0]["delta"] == "1000.00"
    assert "Разница общих оборотов" in result.message
    assert [point["label"] for point in result.charts[0]["points"]] == [
        "Контрагент Б / 01.01.2025 - 31.01.2025", "Контрагент Б / 01.01.2024 - 31.01.2024"]
    expected = Expected(status="completed", chart_type="bar")
    assert grade(result, expected)["passed"]
    left, right = result.charts[0]["points"]
    left["label"], right["label"] = right["label"], left["label"]
    assert not grade(result, expected)["checks"]["chart_labels"]


def test_top_labels_include_the_counterparty_when_comparing_filtered_periods():
    result = run("Сравни топ-1 по продажам по направлению Разработка ПО за январь 2025 и январь 2024 на диаграмме.",
                 intent(operation="get_top_counterparties", metric="demo_sales", limit=1, chart="bar",
                        requests=[request()]))
    expected = Expected(status="completed", chart_type="bar")
    assert grade(result, expected)["passed"], result
    point = result.charts[0]["points"][0]
    assert point["label"] == "Контрагент А / Разработка ПО / 01.01.2025 - 31.01.2025"
    point["label"] = point["label"].replace("Контрагент А", "Контрагент Б")
    assert not grade(result, expected)["checks"]["chart_labels"]


@pytest.mark.parametrize("operation,groups,limit", [
    ("get_top_counterparties", ["direction_id"], 5),
    ("get_top_counterparties", [], 101),
    ("get_sales_turnovers", [], 3),
])
def test_unsupported_sales_slices_are_not_silently_discarded(operation, groups, limit):
    result = run("Покажи продажи за январь 2025 по направлениям.",
                 intent(metric="demo_sales", operation=operation, group_by=groups,
                        requests=[request(direction=None)], limit=limit))
    assert result.status != "completed" and not result.plan and not result.results


@pytest.mark.parametrize("names,expected_id", [
    (["Альфа"], None),
    (["Альфа", "ООО «Альфа Трейд»"], "demo-b"),
    (["ООО «Альфа Трейд»", "Альфа ТРЕЙД"], None),
])
def test_counterparty_retry_requires_unique_normalized_name(names, expected_id):
    backend = FixtureBackend()
    backend.data["counterparties"] = [{"id": key, "name": name} for key, name in zip(("demo-a", "demo-b"), names)]
    selection = {**request(direction=None), "counterparty_text": "Альфа-Трейд"}
    result = run("Продажи по Альфа-Трейд за январь 2025.",
                 intent(operation="get_sales_turnovers", metric="demo_sales", requests=[selection]), backend=backend)
    queries = [call["arguments"]["query"] for call in backend.calls
               if call["operation"] == "resolve_dimension" and call["arguments"]["dimension"] == "counterparty"]
    assert queries == ["Альфа-Трейд", "альф"]
    if expected_id is None:
        assert result.status == "needs_clarification" and not result.plan
        assert not any(call["operation"] == "get_sales_turnovers" for call in backend.calls)
    else:
        assert result.status == "completed", result
        assert result.plan["steps"][0]["arguments"]["filters"]["counterparty_id"] == expected_id


@pytest.mark.parametrize("operation", ["get_sales_turnovers", "get_top_counterparties"])
@pytest.mark.parametrize("history,question,expected", [
    ("", "Сколько выручки за январь 2025?", "unsupported"),
    ("Пользователь: Какая выручка?\nАссистент: Показать продажи?", "За январь 2025", "unsupported"),
    ("user: Какая выручка?\nassistant: За какой период?", "По направлению «Продажа оборудования» за январь 2025", "unsupported"),
    ("user: Какая выручка от продаж?", "По контрагенту ООО «Продажи» за январь 2025", "unsupported"),
    ("user: Какая выручка?", "Топ-5 клиентов за январь 2025", "unsupported"),
    ("user: Какая выручка?", "По покупателям за январь 2025", "unsupported"),
    ("user: Продажи?\nassistant: Какая выручка?", "За январь 2025", "completed"),
    ("user: Какая выручка?\nassistant: Уточните.\nuser: Нет, нужны продажи.", "За январь 2025", "completed"),
    ("Пользователь: Какая выручка?", "Покажи продажи, а не выручку за январь 2025.", "completed"),
    ("", "Нужны не выручка, а продажи за январь 2025.", "completed"),
    ("", "Нужны не продажи, а выручка за январь 2025.", "unsupported"),
    ("", "Выручка, точнее оборот продаж за январь 2025.", "completed"),
    ("", "Выручка и продажи за январь 2025.", "needs_clarification"),
    ("", "Не выручка за январь 2025.", "needs_clarification"),
])
def test_demo_sales_respect_last_explicit_user_metric(operation, history, question, expected):
    backend = FixtureBackend()
    backend.metrics["demo_sales"]["approval"] = "demo"
    payload = intent(operation=operation, metric="demo_sales", requests=[request(direction=None)])
    result = asyncio.run(AnalyticsAgent(IntentModel(outputs=[payload]), backend).arun(
        question, replace(backend.context("test"), allow_demo_metrics=True),
        current_date=TODAY, selected_organization_id="demo-org", history=history))
    if expected == "unsupported":
        assert result.error["code"] == "UNSUPPORTED_METRIC"
    else:
        assert result.status == expected, result
    if expected != "completed":
        assert not result.plan and not any(call["operation"] == operation for call in backend.calls)


@pytest.mark.parametrize("corruption", [None, "filters", "group_by", "limit", "order", "duplicate", "rank", "missing_rank", "name"])
def test_top_checks_selection_and_ranking_before_display(corruption):
    backend = FixtureBackend()
    original = backend.call

    async def corrupted(operation, arguments, **kwargs):
        result = await original(operation, arguments, **kwargs)
        if operation == "get_top_counterparties":
            source, rows = result.sources[0], result.data["rows"]
            source.update(kind="odata", group_by=["counterparty_id"], limit=arguments["limit"])
            for position, row in enumerate(rows, 1):
                row["rank"] = position
            if corruption == "filters":
                source["filters"] = {"direction_id": "demo-support"}
            elif corruption == "group_by":
                source["group_by"] = ["direction_id"]
            elif corruption == "limit":
                source["limit"] = 1
            elif corruption == "order":
                rows[0]["value"], rows[1]["value"] = rows[1]["value"], rows[0]["value"]
            elif corruption == "duplicate":
                rows[1]["counterparty_id"] = rows[0]["counterparty_id"]
            elif corruption == "rank":
                rows[1]["rank"] = 1
            elif corruption == "missing_rank":
                rows[1].pop("rank")
            elif corruption == "name":
                rows[0].pop("counterparty_name")
        return result

    backend.call = corrupted
    result = run("Топ 2 контрагентов по продажам за январь 2025 на диаграмме.",
                 intent(operation="get_top_counterparties", metric="demo_sales", limit=2,
                        requests=[request(direction=None)], chart="bar"), backend=backend)
    if corruption is None:
        assert result.status == "completed" and result.verification["status"] == "passed"
        assert [point["label"] for point in result.charts[0]["points"]] == ["Контрагент Б", "Контрагент А"]
    else:
        assert result.error["code"] == "INVALID_RESULT"
        assert not result.results and not result.charts and not result.verification


def test_balance_requires_a_day_instead_of_silently_using_month_start():
    result = run('Остатки за январь 2025.',
                 intent(operation="get_customer_balances", metric="demo_balances",
                        requests=[request(direction=None)]))
    assert result.status == "needs_clarification" and not result.results


def test_monthly_split_does_not_depend_on_model_computing_month_dates():
    payload = intent(requests=[request(period="Q1 2025")], time_grain="none", chart="bar")
    result = run('Поступления по «Разработка ПО» за Q1 2025 по месяцам на диаграмме.', payload)
    assert result.status == "completed", result
    assert [s["arguments"]["period"]["start"] for s in result.plan["steps"]] == ["2025-01-01", "2025-02-01", "2025-03-01"]


@pytest.mark.parametrize("lookup_case,expected_calls", [("single", 1), ("empty", 1), ("fallback", 2)])
@pytest.mark.parametrize("dimension", ["organization", "direction", "counterparty"])
def test_incomplete_dimension_search_requires_clarification_without_calculation(dimension, lookup_case, expected_calls):
    backend = FixtureBackend()
    original = backend.call
    lookups = []

    async def incomplete(operation, arguments, **kwargs):
        result = await original(operation, arguments, **kwargs)
        if operation == "resolve_dimension" and arguments["dimension"] == dimension:
            lookups.append(arguments["query"])
            if lookup_case == "fallback" and len(lookups) == 1:
                result = result.model_copy(update={"data": []})
            else:
                result = result.model_copy(update={"complete": False,
                    "data": [] if lookup_case == "empty" else result.data})
        return result

    backend.call = incomplete
    if dimension == "counterparty":
        question = 'Продажи по контрагенту «Контрагент А» за январь 2025.'
        payload = intent(metric="demo_sales", operation="get_sales_turnovers",
            requests=[{**request(direction=None), "counterparty_text": "Контрагент А"}])
    elif dimension == "organization":
        question = 'Поступления организации «Тестовая организация» по «Разработка ПО» за январь 2025.'
        payload = intent(requests=[request(organization="Тестовая организация")])
    else:
        question = 'Поступления по «Разработка ПО» за январь 2025.'
        payload = intent()
    result = run(question, payload, backend=backend)
    assert result.status == "needs_clarification", result
    topic = {"organization": "организац", "direction": "направлен", "counterparty": "контрагент"}[dimension]
    assert "неполн" in result.message.casefold() and topic in result.message.casefold()
    assert result.plan is None and not result.results and not result.charts
    assert len(lookups) == expected_calls
    assert not any(call["operation"] in {"get_cash_receipts_by_direction", "get_sales_turnovers"} for call in backend.calls)


def test_selected_organization_lookup_also_requires_complete_response():
    backend = FixtureBackend()
    original = backend.call

    async def incomplete(operation, arguments, **kwargs):
        result = await original(operation, arguments, **kwargs)
        if operation == "resolve_dimension" and arguments["dimension"] == "organization":
            return result.model_copy(update={"complete": False})
        return result

    backend.call = incomplete
    result = run('Поступления по «Разработка ПО» за январь 2025.', intent(), backend=backend)
    assert result.status == "needs_clarification" and "неполн" in result.message.casefold()
    assert result.plan is None and not result.results


@pytest.mark.parametrize("operation", ["get_metric_definition", "get_entity_schema", "resolve_dimension"])
@pytest.mark.parametrize("code,retryable,details", [
    ("TIMEOUT", True, {"stage": "connect", "attempts": 2, "request_id": "test-timeout"}),
    ("ODATA_AUTH", False, {"stage": "http", "upstream_status": 401, "request_id": "test-auth"}),
])
def test_preparation_preserves_backend_error_details(operation, code, retryable, details):
    backend = FixtureBackend()
    original = backend.call
    message = "Тестовая ошибка источника данных."

    async def failing(name, *args, **kwargs):
        if name == operation:
            raise BackendError(code, message, retryable, details=details)
        return await original(name, *args, **kwargs)

    backend.call = failing
    result = run('Поступления по «Разработка ПО» за январь 2025.', intent(), backend=backend)
    expected = {"code": code, "message": message, "retryable": retryable, "details": details}
    assert result.status == "failed" and result.error == expected
    assert result.plan is None and not result.results and not result.charts
    failure = next(event["result"]["error"] for event in result.trace
                   if event.get("result", {}).get("ok") is False)
    assert failure == expected
    assert result.model_calls == (0 if operation == "get_metric_definition" else 1)
