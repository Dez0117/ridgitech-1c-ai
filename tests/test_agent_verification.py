"""Контроль суммы, состава шагов и объяснений на синтетике и локальном HTTP-транспорте."""
from copy import deepcopy

import pytest

from agent.fixture_backend import FixtureBackend
from agent.presentation import answer, verify_results
from services.onec_data.models import SALES, SALES_METRIC_ID
from tests.test_onec_sales import SalesFixture
from tests.test_structured_agent import intent, request, run


def sales(*, period="январь 2025", limit=None):
    operation = "get_top_counterparties" if limit else "get_sales_turnovers"
    payload = intent(metric="demo_sales", operation=operation, limit=limit,
                     requests=[request(period=period, direction=None)])
    if limit is None:
        payload["group_by"] = ["counterparty_id"]
    question = f"Топ-{limit} контрагентов по продажам за {period}" if limit else f"Продажи за {period} по контрагентам"
    result = run(question, payload)
    assert result.status == "completed", result
    return result


def test_explanation_uses_each_step_volume_and_one_shared_source():
    result = run("Сравни поступления по Разработка ПО за январь 2025 и январь 2024.",
                 intent(requests=[request(), request(period="январь 2024")]))
    assert result.status == "completed"
    message = result.message
    assert message.count("Как посчитано") == message.count("DemoReceipts") == 1
    assert "Шаг 1. Исходных строк - 2" in message and "Шаг 2. Исходных строк - 0" in message
    assert "проведённых операций в RUB" in message and "Направление: Разработка ПО" in message
    assert message.count("не подтверждает нулевой итог") == 1
    assert "независим" not in message and "обороты по шагам" not in message
    assert result.verification["checks"]["cross_step_totals"] is None


@pytest.mark.parametrize("damage", [
    lambda r: r.update(step_id="another_step"),
    lambda r: r["arguments"]["period"].update(start="2025-01-03"),
    lambda r: r["sources"][0]["mandatory_filters"].update(posted=1),
    lambda r: r["sources"][0].update(as_of="2025-01-03"),
    lambda r: r["stats"].update(truncated=1),
    lambda r: r["data"].update(rows=[], total=None),
    lambda r: r["data"].pop("total"),
    lambda r: r["data"]["rows"][0].update(value="1499.801"),
])
def test_damaged_result_does_not_pass(damage):
    result = sales()
    damaged = deepcopy(result.results)
    damage(damaged[0])
    with pytest.raises(ValueError):
        verify_results(result.plan, damaged, FixtureBackend().metrics)


def test_full_ranking_must_add_up_while_top_one_need_not():
    top = sales(limit=1)
    assert top.verification["checks"]["table_totals"] is None
    assert "список ограничен" in top.message
    full = sales(limit=5)
    full.results[0]["data"]["total"] = "9999.99"
    with pytest.raises(ValueError, match="Сумма таблицы"):
        verify_results(full.plan, full.results, FixtureBackend().metrics)


def test_top_is_checked_against_other_step_for_the_same_selection():
    full, top = sales(), sales(limit=1)
    plan = full.plan
    plan["steps"].append({**top.plan["steps"][0], "step_id": "ranking"})
    records = [*full.results, {**top.results[0], "step_id": "ranking"}]
    verified = verify_results(plan, records, FixtureBackend().metrics)
    assert verified["checks"]["cross_step_totals"] is True
    assert verified["compared_steps"] == [[records[0]["step_id"], "ranking"]]
    message = answer(plan, records, [], None, [], verification=verified)
    assert "обороты по шагам" in message and "demo-org" in message
    records[1]["data"]["rows"][0]["value"] = "1.00"
    with pytest.raises(ValueError, match="Рейтинг"):
        verify_results(plan, records, FixtureBackend().metrics)
    records[1]["data"]["total"] = "1.00"
    with pytest.raises(ValueError, match="обороты"):
        verify_results(plan, records, FixtureBackend().metrics)


class VerifySalesSource(SalesFixture):
    async def test_source_and_batched_join_match_the_catalog_and_counts(self):
        result = await self.ranking_answer(2, "январь 2025")
        message = result.message
        assert SALES in message and "пакетное соединение" in message
        assert "Контрагент_Key" in message and "Catalog_Контрагенты.Ref_Key" in message
        assert "Исходных строк - 7, строк справочника - 2" in message
        context = await self.context()
        definition = await self.backend.call("get_metric_definition", {"metric_id": SALES_METRIC_ID},
                                             context=context, timeout=10)
        for damage in (
            lambda src: src.update(base_id="different"),
            lambda src: src.pop("retrieved_at"),
            lambda src: src.update(order_by=["value asc"]),
            lambda src: src["joins"].clear(),
            lambda src: src["joins"][0].update(rows=1),
            lambda src: src["joins"][0].update(to="OtherField"),
        ):
            damaged = deepcopy(result.results)
            damage(damaged[0]["sources"][0])
            with pytest.raises(ValueError):
                verify_results(result.plan, damaged, {SALES_METRIC_ID: definition.data}, base_id=context.base_id)
