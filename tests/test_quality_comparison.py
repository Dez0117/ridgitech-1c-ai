import json
from datetime import date

import pytest

from agent.evaluation import EvalCase, Expected, grade
from agent.models import AgentResult
from scripts.analyze_quality import analyze


def make_runs(folder, case, *, complete=True):
    for seed in ([42, 43, 44] if complete else [42]):
        target = folder / f"seed{seed}"
        target.mkdir(parents=True)
        (target / "manifest.json").write_text(json.dumps({"provider": {"model": "test-only", "seed": seed}, "dataset_hash": "frozen", "code_hash": "frozen-code"}))
        result = AgentResult(status="needs_clarification", request_id="test", message="За какой период?", cost_usd="0")
        record = {"case_id": case.id, "run_key": case.id + "#1", "input": case.model_dump(mode="json", exclude={"expect"}),
                  "result": result.model_dump(mode="json")}
        (target / "results.jsonl").write_text(json.dumps(record) + "\n")


def test_comparison_requires_three_complete_runs_on_identical_data(tmp_path):
    case = EvalCase(id="test", question="Поступления", current_date=date(2026, 11, 16), expect=Expected(status="needs_clarification"))
    mapping = {case.id: case}; splits = {case.id: {"split": "heldout"}}
    make_runs(tmp_path / "complete", case)
    result = analyze(tmp_path / "complete", mapping, splits)
    assert result["summary"]["passed"] == 3 and result["stable_cases"] == 1
    assert result["groups"]["clarification"]["passed"] == 3
    assert [r["seed"] for r in result["runs"]] == [42, 43, 44]
    assert result["failure_details"] == []
    make_runs(tmp_path / "incomplete", case, complete=False)
    with pytest.raises(ValueError):
        analyze(tmp_path / "incomplete", mapping, splits)
    path = tmp_path / "complete/seed43/manifest.json"
    manifest = json.loads(path.read_text()); manifest["dataset_hash"] = "changed"; path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        analyze(tmp_path / "complete", mapping, splits)


def test_chart_score_rejects_right_numbers_with_wrong_units_or_sources():
    record = {"step_id": "a", "tool": "get_cash_receipts_by_direction", "data": {"rows": [{"value": "1.00"}], "unit": "RUB"}}
    result = AgentResult(status="completed", request_id="x", message="1.00", results=[record],
                         charts=[{"type": "bar", "unit": "USD", "source_steps": ["other"],
                                  "points": [{"label": "A", "value": "1.00", "step_id": "a"}]}])
    score = grade(result, Expected(status="completed", chart_type="bar"))
    assert score["checks"]["chart_values"] is True
    assert not score["checks"]["chart_units"] and not score["checks"]["chart_sources"]


def test_chart_score_binds_each_value_to_its_own_calculation_step():
    records = [{"step_id": step, "data": {"rows": [{"value": value}], "unit": "RUB"}}
               for step, value in [("jan", "1.00"), ("feb", "2.00")]]
    result = AgentResult(status="completed", request_id="x", message="chart", results=records,
                         charts=[{"type": "bar", "unit": "RUB", "source_steps": ["feb", "jan"],
                                  "points": [{"label": "Jan", "value": "1.00", "step_id": "feb"},
                                             {"label": "Feb", "value": "2.00", "step_id": "jan"}]}])
    score = grade(result, Expected(status="completed", chart_type="bar"))
    assert score["checks"]["chart_values"] is True
    assert score["checks"]["chart_sources"] is False
