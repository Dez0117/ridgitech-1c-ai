"""Искусственные результаты с теми же входами и эталонами, что у agent eval."""
import hashlib
import json

import pytest

from agent.evaluation import read_cases
from scripts.summarize_agent_v3 import ACCEPTANCE, GOLDEN, report


def run(folder, seed, *, fault=None, dataset=GOLDEN):
    folder.mkdir(parents=True)
    cases = read_cases(dataset)
    payload = "".join(c.model_dump_json() + "\n" for c in cases).encode()
    manifest = {"provider": {"model": "test", "seed": seed}, "timeout_seconds": 60,
                "backend": "onec_replay", "dataset_hash_kind": "pages", "agent": {}, "repeat": 1,
                "dataset_hash": ("b" if fault == "snapshot" else "a") * 64, "code_hash": "version",
                "cases_hash": hashlib.sha256(payload).hexdigest(), "allow_demo_metrics": True,
                "reference": json.loads(dataset.with_suffix(".meta.json").read_bytes())}
    rows = []
    for case in cases:
        passed = seed == 43 or fault == "fixed" or case.id not in {"cash-canonical", "clarify-period"}
        rows.append({"case_id": case.id, "run_key": case.id + "#1",
                     "input": case.model_dump(mode="json", exclude={"expect"}),
                     "expected": case.expect.model_dump(mode="json"),
                     "grade": {"passed": passed, "checks": {"test": passed}},
                     "result": {"status": case.expect.status if passed else "completed",
                                "message": "PRIVATE", "elapsed_seconds": len(rows) + 1,
                                "cost_usd": "0.01", "usage": {}}})
    if fault == "duplicate":
        rows[-1] = rows[0]
    summary = {"complete": fault != "incomplete", "cases": len(rows), "planned_cases": len(rows),
               "passed": sum(r["grade"]["passed"] for r in rows)}
    (folder / "cases.jsonl").write_bytes(payload + (b"\n" if fault == "hash" else b""))
    (folder / "manifest.json").write_text(json.dumps(manifest))
    (folder / "summary.json").write_text(json.dumps(summary))
    (folder / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_summary_counts_questions_once_per_operation_and_aggregates_seeds(tmp_path):
    run(tmp_path / "seed42", 42)
    run(tmp_path / "seed43", 43)
    summary = report(tmp_path)
    assert summary["stable_cases"] == 58 and summary["passed"] == 118
    assert summary["wrong_completed"] == 2 and summary["unexpected_completed"] == 1
    assert summary["cost_usd"] == "1.20" and summary["p95_seconds"] == 57
    assert summary["by_split"]["dev"] == {"passed": 88, "cases": 90}
    assert summary["by_split"]["heldout"] == {"passed": 30, "cases": 30}
    assert summary["by_status"]["completed"] == {"passed": 71, "cases": 72}
    assert sum(group["cases"] for group in summary["by_operation"].values()) == 72
    assert "PRIVATE" not in json.dumps(summary)
    with pytest.raises(ValueError, match="seed"):
        report(tmp_path / "seed42", tmp_path / "seed43")
    run(tmp_path / "improved", 42, fault="fixed")
    assert report(tmp_path / "seed42", tmp_path / "improved")["change_pp"] == 3.33


@pytest.mark.parametrize("fault", ["incomplete", "duplicate", "hash", "snapshot"])
def test_summary_rejects_mismatches(tmp_path, fault):
    run(tmp_path / "before", 42)
    run(tmp_path / "after", 42, fault=fault)
    with pytest.raises(ValueError):
        report(tmp_path / "before", tmp_path / "after")


def test_acceptance_summary_stays_separate_from_golden(tmp_path):
    run(tmp_path / "seed42", 42, dataset=ACCEPTANCE)
    run(tmp_path / "seed43", 43, dataset=ACCEPTANCE)
    summary = report(tmp_path, acceptance=True)
    assert summary["by_split"] == {"acceptance": {"passed": 32, "cases": 32}}
    assert summary["unique_cases"] == 16 and len(summary["by_operation"]) == 8
    with pytest.raises(ValueError):
        report(tmp_path)
