"""Проверки локального нагрузочного прогона без доступа к публикации заказчика."""

import asyncio
from collections import Counter
import json
from unittest.mock import patch

import pytest

from scripts import benchmark_onec as bench
from scripts.onec_load_source import LocalOData


def test_local_benchmark_covers_all_tools_cache_and_batched_joins(tmp_path, monkeypatch):
    monkeypatch.setenv("ODATA_BASE_URL", "https://must-not-be-used.invalid")
    monkeypatch.setenv("ONEC_SEMANTIC_CATALOG", str(tmp_path / "missing.toml"))
    output = tmp_path / "out" / "report.json"
    argv = ["benchmark", "--rows", "41", "--parallel", "2", "--page-size", "20",
            "--latency-ms", "1", "--out", str(output)]
    with patch("sys.argv", argv):
        assert bench.main() == 0
    report = json.loads(output.read_text())
    assert report["mode"] == "local_mock_odata" and report["passed"]
    assert report["samples"] == 22
    assert {group["metric"] for group in report["groups"]} == set(bench.OPERATIONS)
    for key in ("odata_bytes", "odata_requests"):
        assert report[key] == sum(group[key] for group in report["groups"]) > 0
    for group in report["groups"]:
        assert not group["errors"] and group["passed"]
        assert group["limit_seconds"] == (10 if group["phase"] == "warm" else 60)
        if group["phase"] == "cold":
            assert group["cache_hits"] == 1 and group["odata_requests"] == 3
        if group["phase"] == "warm":
            assert group["cache_hits"] == 2 and group["odata_requests"] == 0
        if group["metric"] == "top":
            assert group["join_requests"] == 4
    with pytest.raises(SystemExit):
        bench.options(["--out", str(output)])


def test_isolated_balance_does_not_count_bootstrap_as_balance_read():
    report = asyncio.run(bench.run(bench.options(["--metric", "balances", "--rows", "20", "--parallel", "2"])))
    assert report["passed"] and report["samples"] == 4
    cold, warm = report["groups"]
    assert cold["odata_requests"] == 4 and warm["odata_requests"] == 0


def test_failed_samples_and_deadline_excess_are_never_passed():
    async def measured(*args):
        return 10.1, "INVALID_RESULT", {"cache_hit": 1}

    with patch.object(bench, "measure", side_effect=measured):
        source = LocalOData(20, 0)
        report = asyncio.run(bench.wave(None, source, "balances", "warm", bench.options(["--parallel", "2"]), "", []))
    assert report["over_limit"] == 2
    assert report["errors"] == Counter(INVALID_RESULT=2)
    assert not report["passed"]


@pytest.mark.parametrize("args", [
    ["--rows", "4981"], ["--parallel", "0"], ["--rps", "nan"], ["--rounds", "-1"],
    ["--page-size", "1"], ["--latency-ms", "inf"], ["--url", "https://not-supported.invalid"],
])
def test_load_is_bounded_and_cannot_target_remote_service(args):
    with pytest.raises(SystemExit):
        bench.options(args)
