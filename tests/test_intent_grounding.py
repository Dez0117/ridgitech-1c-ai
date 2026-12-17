"""Детерминированная сверка запроса и предложенного моделью плана, без сети."""
import asyncio

import pytest

from agent.fixture_backend import FixtureBackend
from agent.grounding import RECEIPTS, SALES, SALES_RECEIPTS, TOP
from agent.planning import sales_receipts_issue
from tests.test_balance_agent import Balances, run as debt, selection
from tests.test_structured_agent import TODAY, intent, request, run


def sales(*requests, operation=SALES, **options):
    return intent(metric="demo_sales", operation=operation,
                  requests=list(requests) or [request(direction=None)], **options)


def rejected(question, payload, *, history="", backend=None):
    backend = backend or FixtureBackend()
    result = run(question, payload, history=history, backend=backend)
    assert result.status == "needs_clarification" or (result.error or {}).get("code") == "UNSUPPORTED_METRIC", result
    assert not any(call["operation"] in SALES_RECEIPTS for call in backend.calls)


@pytest.mark.parametrize("title,span", [
    ("Разработка игр", "Разработка игр"), ("Разработка ПО Плюс", "Разработка ПО"),
    ("Разработка ПО", "Разработка"), ("ПО", "ПО"), ("Разработка ПОП", "Разработка ПО"),
])
def test_neither_lookup_prefix_nor_truncated_title_is_a_filter(title, span):
    rejected(f"Поступления по «{title}» за январь 2025", intent(requests=[request(direction=span)]))


@pytest.mark.parametrize("label,span", [
    ("Техническая поддержка", "технической поддержке"),
    ("Разработка ПО", "разработке ПО"), ("Обучение", "обучению"),
])
def test_inflected_full_name_resolves_to_unique_catalog_entry(label, span):
    backend = FixtureBackend()
    backend.data["directions"][0]["name"] = label
    result = run(f"Поступления по {span} за январь 2025",
                 intent(requests=[request(direction=span)]), backend=backend)
    assert result.status == "completed", result
    assert result.results[0]["arguments"]["direction_id"] == "demo-dev"


def test_unique_explicit_synonym_is_allowed_but_duplicate_is_ambiguous():
    backend = FixtureBackend()
    backend.data["directions"][0]["synonyms"] = ["ИТ-проекты"]
    payload = intent(requests=[request(direction="ИТ-проекты")])
    question = "Поступления по направлению «ИТ-проекты» за январь 2025"
    assert run(question, payload, backend=backend).status == "completed"
    backend.data["directions"][1]["synonyms"] = ["ИТ-проекты"]
    backend.calls.clear()
    rejected(question, payload, backend=backend)


def test_delimited_request_uses_full_user_label_before_lookup():
    result = run("поступления / разработка по / январь 2025",
                 intent(requests=[request(direction="разработка")]))
    assert result.status == "completed", result
    assert result.results[0]["arguments"]["direction_id"] == "demo-dev"
    rejected("поступления / разработка игр / январь 2025", intent(requests=[request(direction="разработка")]))


@pytest.mark.parametrize("question", [
    "А теперь по Поддержке?", "Точнее, Поддержка.", "По направлению «Поддержка».",
    "А теперь Поддержка?", "За последнее время", "За май", "А теперь по всем направлениям",
])
def test_latest_filter_or_date_cannot_be_replaced_by_history(question):
    rejected(question, intent(), history="user: Поступления по «Разработка ПО» за январь 2025")


def test_corrected_user_date_replaces_a_stale_model_date():
    result = run("За февраль 2025.", intent(), history="user: Поступления по «Разработка ПО» за январь 2025")
    assert result.status == "completed", result
    assert result.results[0]["arguments"]["period"]["start"] == "2025-02-01"


@pytest.mark.parametrize("question,plan", [
    ("Продажи по направлению «Разработка ПО» за январь 2025", sales()),
    ("Поступления по «Разработка ПО» за январь 2025", sales(request())),
    ("Поступления по «Разработка ПО» за январь 2025 по контрагентам", intent()),
    ("Поступления по «Разработка ПО» за январь 2025", intent(limit=10)),
    ("Продажи за январь 2025 по направлениям", sales()),
    ("Продажи за январь 2025", sales(group_by=["direction_id"])),
    ("Продажи за январь 2025 по каждому покупателю", sales(group_by=["direction_id"])),
    ("Продажи за январь 2025 по кварталам", sales()),
    ("Топ-3 по продажам за январь 2025", sales()),
    ("Топ-3 по продажам за январь 2025", sales(operation=TOP, limit=5)),
    ("Топ-3 направлений по продажам за январь 2025", sales(operation=TOP, limit=3)),
    ("Продажи за январь 2025", sales(operation=TOP, limit=5)),
    ("Сравни поступления по «Разработка ПО» за январь и февраль 2025", intent(requests=[request(), request()])),
    ("Сравни продажи за Q1 и Q2 2025", sales()),
    ("Сравни продажи за январь 2025 и 2024", sales()),
])
def test_mismatched_metric_shape_or_period_never_runs(question, plan):
    rejected(question, plan)


@pytest.mark.parametrize("title,size", [
    ("Тройка лидеров", 3), ("Пятёрка лучших", 5), ("Первые три контрагента", 3),
    ("Десятка лучших", 10), ("Топ‑7 контрагентов", 7), ("Три крупнейших покупателя", 3),
])
def test_missing_rank_size_comes_from_the_question(title, size):
    result = run(f"{title} по обороту продаж за январь 2025", sales(operation=TOP))
    assert result.status == "completed", result
    assert result.results[0]["arguments"]["limit"] == size


def test_comparison_between_total_and_direction_preserves_requested_order():
    question = ("Сравни оборот продаж за январь 2025 по всей организации и отдельно "
                "по направлению «Разработка ПО». Покажи разницу в этом порядке.")
    result = run(question, sales(request(direction=None), request()))
    assert result.status == "completed", result
    assert [row["arguments"]["filters"].get("direction_id") for row in result.results] == [None, "demo-dev"]
    rejected(question, sales(request(), request(direction=None)))
    rejected(question, sales(request()))


def test_explicit_organization_cannot_be_lost_or_truncated():
    for name in ("Иная компания", "Тестовая организация Плюс"):
        rejected(f"По организации «{name}» посчитай поступления по «Разработка ПО» за январь 2025", intent())


def test_new_buyer_in_history_overrides_old_model_name():
    payload = sales({**request(direction=None), "counterparty_text": "Контрагент А"})
    rejected("Точнее, по контрагенту «Контрагент Б».", payload,
             history="user: Продажи контрагенту «Контрагент А» за январь 2025")


def test_verified_selected_company_is_not_a_buyer():
    backend = Balances()
    backend.data["organizations"][0]["name"] = "ООО «Демо-Софт»"
    result = debt("Дебиторская задолженность на сегодня по ООО «Демо-Софт»", backend=backend,
                  selections=[selection(customer="ООО «Демо-Софт»")])
    assert result.status == "completed", result
    assert result.results[0]["arguments"]["counterparty_ids"] == []


def test_rub_equivalent_currency_alias_is_accepted():
    result = run("Поступления по «Разработка ПО» за январь 2025 в рублях", intent(currency="рублях"))
    assert result.status == "completed", result


def test_tools_match_full_legacy_iso_interval_and_verified_direction():
    async def invoke(name, arguments):
        assert name == "resolve_dimension" and arguments == {"dimension": "direction", "query": "Разработка ПО"}
        return {"complete": True, "data": [{"id": "demo-dev", "name": "Разработка ПО"}]}

    def check(end, direction):
        steps = [{"tool": RECEIPTS, "arguments": {
            "period": {"start": "1999-01-01", "end_exclusive": end},
            "direction_id": direction, "organization_id": "demo-org"}}]
        question = "Поступления по «Разработка ПО» с 1999-01-01 до 1999-02-01"
        return asyncio.run(sales_receipts_issue([question], steps, "demo-org", TODAY, invoke))

    assert check("1999-02-01", "demo-dev") is None
    assert check("1999-01-31", "demo-dev")["terminal"]["status"] == "needs_clarification"
    assert check("1999-02-01", "demo-support")["terminal"]["status"] == "needs_clarification"
