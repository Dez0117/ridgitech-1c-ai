import asyncio
import json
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
from agent.fixture_backend import FixtureBackend
from agent.providers import create_qwen_model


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
    ("с 15.01.2025 по 20.01.2025", "2025-01-15", "2025-01-21"),
    ("с 2025-01-15 до 2025-01-21", "2025-01-15", "2025-01-21"),
    ("Поступления с 1 января по 31 марта 2025 включительно", "2025-01-01", "2025-04-01"),
    ("Поступления за 2025 год", "2025-01-01", "2026-01-01"),
    ("первый квартал 2025", "2025-01-01", "2025-04-01"),
    ("Q1 2025", "2025-01-01", "2025-04-01"),
    ("прошлый месяц", "2026-10-01", "2026-11-01"),
    ("предыдущий календарный квартал", "2026-07-01", "2026-10-01"),
    ("последние 30 календарных дней, включая сегодня", "2026-10-18", "2026-11-17"),
    ("вчера", "2026-11-15", "2026-11-16"),
    ("сегодня", "2026-11-16", "2026-11-17"),
])
def test_calendar_is_computed_by_code(text, start, end):
    assert resolve_period(text, TODAY) == [{"start": start, "end_exclusive": end}]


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
