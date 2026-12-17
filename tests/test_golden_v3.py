"""Проверки эталонов v3 без подключения к модели и базе."""
import hashlib
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import get_args

from agent.evaluation import contains, grade, read_cases, read_onec_suite
from agent.models import AgentResult
from services.onec_data.service import ARGUMENTS
from tools._models import BusinessTool


ROOT = Path(__file__).resolve().parents[1] / "evals/onec"
GOLDEN = ROOT / "golden-v3.jsonl"
SPLITS = ROOT / "golden-v3.splits.json"
META = ROOT / "golden-v3.meta.json"


def test_v3_split_and_coverage():
    cases = read_cases(GOLDEN)
    splits = json.loads(SPLITS.read_text(encoding="utf-8"))
    meta = json.loads(META.read_text(encoding="utf-8"))
    assert meta["cases_file_sha256"] == hashlib.sha256(GOLDEN.read_bytes()).hexdigest()
    assert meta["splits_file_sha256"] == hashlib.sha256(SPLITS.read_bytes()).hexdigest()
    assert not meta["customer_approved"]
    assert meta["cases"] == len(cases) == 60
    assert {c.id for c in cases} == splits.keys() == meta["references"].keys()
    assert Counter(c.expect.status for c in cases) == meta["by_status"]
    assert [splits[c.id]["split"] for c in cases] == ["dev"] * 45 + ["heldout"] * 15
    assert len({(c.question, c.history, c.selected_organization_id, c.current_date) for c in cases}) == len(cases)
    prior = {c.question for c in read_cases(ROOT / "golden-v2.jsonl") + read_onec_suite(ROOT)[0]}
    for split in ("dev", "heldout"):
        group = [c for c in cases if splits[c.id]["split"] == split]
        assert len(group) == meta["splits"][split]
        assert {tool for c in group for tool in c.expect.tools} == set(get_args(BusinessTool))
        assert len({row["arguments"]["metric_id"] for c in group for row in c.expect.arguments}) == 7
        assert {c.expect.status for c in group} == {"completed", "needs_clarification", "failed"}
        if split == "heldout":
            assert prior.isdisjoint(c.question for c in group)


def test_v3_inherits_only_compatible_labels():
    by_id = {c.id: c for c in read_cases(GOLDEN)}
    live, _ = read_onec_suite(ROOT)
    assert {c.id for c in live} <= by_id.keys()
    for old in [*live, *read_cases(ROOT / "golden-v2.jsonl")]:
        if old.id not in by_id:
            continue
        new = by_id[old.id]
        assert new.model_dump(exclude={"expect"}) == old.model_dump(exclude={"expect"})
        assert new.expect.status == old.expect.status
        for key in ("tools", "totals", "source_rows", "units", "rows", "source_kind"):
            assert getattr(new.expect, key) == getattr(old.expect, key), old.id
        for actual, expected in zip(new.expect.arguments, old.expect.arguments, strict=True):
            assert contains(actual, expected), old.id
    assert by_id.keys().isdisjoint({"unsupported-sales", "unsupported-top5", "unsupported-receivables",
                                    "unsupported-expenses"})


def test_v3_requires_exact_answers_or_no_calculation():
    for case in read_cases(GOLDEN):
        expect = case.expect
        for pattern in expect.message_patterns:
            re.compile(pattern)
        if expect.status != "completed":
            assert expect.no_calculations and not (expect.tools or expect.arguments or expect.totals)
            if expect.status == "failed":
                assert expect.error_code in {"ACCESS_DENIED", "UNSUPPORTED_METRIC"}
            else:
                assert expect.message_patterns
            # Даже верный текст отказа не засчитывается, если агент принял план.
            response = AgentResult(status=expect.status, request_id="test", message="Уточните вопрос.",
                                   plan={"steps": []}, error={"code": expect.error_code})
            assert not grade(response, expect)["checks"]["no_calculations"]
            continue
        assert expect.source_kind == "odata" and expect.verified and expect.warning_contains
        assert expect.chart_type in {"none", "bar", "line"}
        assert expect.units == ["ед. учёта"] * len(expect.tools)
        assert expect.tools
        for tool, step, total, count in zip(expect.tools, expect.arguments, expect.totals, expect.source_rows, strict=True):
            args = step["arguments"]
            validated = ARGUMENTS[tool].model_validate_json(json.dumps(args)).model_dump(mode="json")
            assert validated == args, case.id
            assert args["organization_id"] == case.selected_organization_id
            assert args["metric_id"] == ("sales_turnovers" if tool == "get_top_counterparties" else tool[4:])
            if total is None:
                assert count == 0 and expect.message_patterns
            else:
                assert count > 0 and re.fullmatch(r"-?\d+\.\d{2}", total)
            if tool == "get_net_cash_flow":
                parts = step["data"]
                assert Decimal(parts["inflows"]) - Decimal(parts["outflows"]) == Decimal(total)
        if len(expect.tools) == 2:
            first, second = map(Decimal, expect.totals)
            assert str(first - second) == expect.comparison_delta


def test_v3_new_intervals_and_rankings_use_published_references():
    labels = {c.id: c.expect for c in read_cases(GOLDEN)}
    for combined, monthly in (("receipts-inclusive-months", "chart-monthly-line"),
                              ("net-exclusive-months", "live-cash-net-compare")):
        expected, source = labels[combined], labels[monthly]
        assert expected.arguments[0]["arguments"]["period"] == {"start": "2025-01-01", "end_exclusive": "2025-03-01"}
        assert expected.totals == [str(sum(map(Decimal, source.totals[:2])))]
        assert expected.source_rows == [sum(source.source_rows[:2])]
        if combined == "net-exclusive-months":
            for key in ("inflows", "outflows"):
                assert expected.arguments[0]["data"][key] == str(sum(Decimal(a["data"][key]) for a in source.arguments))
    top = labels["live-top5-q1"]
    for name in ("live-top5-q1", "top-follow-up"):
        ranking = labels[name]
        limit = ranking.arguments[0]["arguments"]["limit"]
        assert len(ranking.rows) == limit and ranking.rows == top.rows[:limit]
        assert [row["rank"] for row in ranking.rows] == list(range(1, limit + 1))
        assert ranking.totals == labels["sales-previous-quarter"].totals
        assert sum(Decimal(row["value"]) for row in ranking.rows) < Decimal(ranking.totals[0])
