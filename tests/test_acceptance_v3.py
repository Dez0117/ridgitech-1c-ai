"""Контрольный набор меняет только формулировки, сохраняя исходные эталоны v3."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re

from agent.evaluation import read_cases


def test_acceptance_v3_has_new_questions_and_unchanged_references():
    folder = Path(__file__).resolve().parents[1] / "evals/onec"
    path = folder / "acceptance-v3.jsonl"
    meta = json.loads(path.with_suffix(".meta.json").read_bytes())
    original = folder / "golden-v3.jsonl"
    assert meta["version"] == "onec-acceptance-v3" and meta["source"] == original.name
    assert sha256(path.read_bytes()).hexdigest() == meta["cases_file_sha256"]
    assert sha256(original.read_bytes()).hexdigest() == meta["source_sha256"]
    base = {c.id: c for c in read_cases(original)}
    cases = read_cases(path)
    assert len(cases) == meta["cases"] == len(set(meta["references"].values())) == 16
    assert {c.id for c in cases} == meta["references"].keys()
    assert Counter(c.expect.status for c in cases) == meta["by_status"] == {
        "completed": 10, "needs_clarification": 4, "failed": 2,
    }
    assert len({tool for c in cases for tool in c.expect.tools}) == 8

    def normalized(question):
        return re.findall(r"\w+", question.casefold().replace("ё", "е"))

    seen = [normalized(c.question) for c in [*base.values(), *read_cases(folder / "golden-v2.jsonl")]]
    for case in cases:
        assert normalized(case.question) not in seen
        seen.append(normalized(case.question))
        source = base[meta["references"][case.id]]
        assert case.expect == source.expect
        assert case.current_date == source.current_date
        assert case.selected_organization_id == source.selected_organization_id
        assert bool(case.history) == bool(source.history)
