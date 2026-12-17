"""Контроль неизменности дополнительных вопросов, эталонов и границ локальных срезов."""
from collections import Counter
from decimal import Decimal
import json
import re

import pytest

from agent.evaluation import read_cases
from scripts.prepare_challenge_v3 import DATA, read_dataset, select_part
from scripts.summarize_agent_v3 import report
from services.onec_data.service import ARGUMENTS


def test_new_questions_have_no_overlap_or_incomplete_labels():
    meta, cases, base = read_dataset()
    history = [*base.values(), *read_cases(DATA.with_name("acceptance-v3.jsonl"))]
    previous = {case.id for case in history}
    seen = {tuple(re.findall(r"\w+", case.question.casefold().replace("ё", "е")))
            for case in history + read_cases(DATA.with_name("golden-v2.jsonl"))}
    assert len(cases) == meta["cases"] == len(meta["references"]) == 84
    assert Counter(c.expect.status for c in cases) == meta["by_status"] == {
        "completed": 60, "needs_clarification": 14, "failed": 10}
    assert len({tool for c in cases for tool in c.expect.tools}) == 8
    assert sum(bool(c.history) for c in cases) == 25
    assert sum(ref.get("derived", False) for ref in meta["references"].values()) == 20
    for case in cases:
        key = tuple(re.findall(r"\w+", case.question.casefold().replace("ё", "е")))
        assert key not in seen and case.id not in previous
        seen.add(key)
        ref = meta["references"][case.id]
        assert ref["skill"] and ref["sources"] and all(s.split("#")[0] in previous for s in ref["sources"])
        e = case.expect
        if e.status != "completed":
            assert e.no_calculations and not (e.arguments or e.tools or e.totals)
            if e.status == "failed":
                assert e.error_code in ("ACCESS_DENIED", "UNSUPPORTED_METRIC")
            else:
                assert e.message_patterns and all(re.compile(pattern) for pattern in e.message_patterns)
            continue
        assert e.verified and e.source_kind == "odata" and e.warning_contains and e.chart_type
        for tool, step, unit, count, total, origin in zip(
                e.tools, e.arguments, e.units, e.source_rows, e.totals, ref["sources"], strict=True):
            args = step["arguments"]
            assert ARGUMENTS[tool].model_validate_json(json.dumps(args)).model_dump(mode="json") == args
            assert args["organization_id"] == case.selected_organization_id and unit == "ед. учёта"
            assert (count == 0) == (total is None)
            if total is None:
                assert e.message_patterns
            elif tool == "get_net_cash_flow":
                assert Decimal(step["data"]["inflows"]) - Decimal(step["data"]["outflows"]) == Decimal(total)
            parent, pos = origin.split("#")
            source, index = base[parent].expect, int(pos) - 1
            if ref.get("derived"):
                period, whole = args["period"], source.arguments[index]["arguments"]["period"]
                assert whole["start"] <= period["start"] < period["end_exclusive"] <= whole["end_exclusive"]
                continue
            assert (tool, total, count) == (source.tools[index], source.totals[index], source.source_rows[index])
            if tool == "get_top_counterparties":
                assert e.rows == source.rows[:args["limit"]]
                assert args == {**source.arguments[index]["arguments"], "limit": args["limit"]}
            else:
                assert step == source.arguments[index]
        if len(e.tools) == 2:
            assert Decimal(e.comparison_delta) == Decimal(e.totals[0]) - Decimal(e.totals[1])


def test_offline_slices_are_half_open_and_reject_unavailable_data():
    rows = [{"Period": "2025-02-01T00:00:00", "ВидДвиженияДС": "Выбытие"},
            {"Period": "2025-02-15T00:00:00", "ВидДвиженияДС": "Поступление"},
            {"Period": "2025-03-01T00:00:00", "ВидДвиженияДС": "Выбытие"}]
    args = {"metric_id": "cash_outflows", "organization_id": "org",
            "period": {"start": "2025-02-01", "end_exclusive": "2025-03-01"}}
    assert select_part(rows, args, "net-exclusive-months", args) == rows[:1]
    for invalid in [{"organization_id": "another"}, {"direction_id": "d"}, {"metric_id": "sales_turnovers"},
                    {"period": {"start": "2025-02-01", "end_exclusive": "2025-03-02"}}]:
        with pytest.raises(ValueError):
            select_part(rows, {**args, **invalid}, "net-exclusive-months", args)


def test_separate_challenge_summary_rejects_empty_folder(tmp_path):
    with pytest.raises(ValueError, match="папку"):
        report(tmp_path, challenge=True)
