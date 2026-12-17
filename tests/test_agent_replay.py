"""Запись и чтение страниц OData на локальной модели 1С, без сети и внешней LLM."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date
import hashlib
import json

import httpx
import pytest

from agent import AnalyticsAgent
from agent.evaluation import EvalCase, Expected, grade
from agent.onec_replay import ReplayBackend, page_id
from scripts.benchmark_onec import PERIOD, control
from scripts.capture_agent_cases import capture
from scripts.check_onec import CheckIntentPlanner
from scripts.onec_load_source import LocalOData, ORG, TOP, party
from services.onec_data.config import DataSettings
from services.onec_data.models import CASH_BALANCE, CATALOGS, SALES
from tools import BackendError


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    async def reject(*args, **kwargs):
        pytest.fail("Запись и повтор тестового снимка не должны обращаться к сети")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject)


@asynccontextmanager
async def replay(folder):
    backend = ReplayBackend(folder)
    try:
        yield backend
    finally:
        await backend.close()


def local_case(metric, parameters, total):
    question, intent = control(metric)
    arguments = {"organization_id": ORG, "metric_id": intent["metric_id"], **parameters}
    return EvalCase(id=metric, question=question, selected_organization_id=ORG,
                    current_date=date(2025, 2, 1),
                    expect=Expected(status="completed", tools=[intent["operation"]],
                                    arguments=[{"arguments": arguments}], totals=[total],
                                    units=["ед. учёта"], source_rows=[120], source_kind="odata", verified=True))


@pytest.fixture
def snapshot(tmp_path):
    source = LocalOData(120, 0)
    settings = DataSettings(
        _env_file=None, odata_base_url="https://load.invalid/odata",
        odata_username="fake-user", odata_password="fake-password", onec_data_token="",
        onec_base_id="local", onec_organization_ids="", onec_semantic_catalog=None,
        onec_metadata_state_dir=None, onec_metadata_refresh_seconds=0,
        odata_page_size=100, odata_max_rows=5000, odata_requests_per_second=50, odata_max_retries=0,
    )
    top = local_case("top", {"period": PERIOD, "limit": TOP, "filters": {}}, "5260.00")
    balance = local_case("cash-balance", {"as_of": "2025-02-01T00:00:00+03:00"}, "300.00")
    skipped = EvalCase(id="missing-date", question="Покажи продажи.", expect=Expected(status="needs_clarification"))
    folder = tmp_path / "pages"
    cases = [top, top.model_copy(update={"id": "same-selection"}), skipped, balance]
    count = asyncio.run(capture(cases, folder, settings, transport=httpx.MockTransport(source)))
    return folder, source.requests, count, (top, balance)


def test_capture_deduplicates_across_questions_and_keeps_both_pages(snapshot):
    folder, requests, count, _ = snapshot
    # Один и тот же рейтинг дважды читает регистр и имена. Вторая выборка использует сохранённые страницы.
    assert requests == Counter({"$metadata": 1, CATALOGS["organization"]: 1, CATALOGS["direction"]: 1,
                                SALES: 2, CATALOGS["counterparty"]: 2, CASH_BALANCE: 2})
    raw = (folder / "manifest.json").read_text(encoding="utf-8")
    assert all(value not in raw for value in ("load.invalid", "fake-user", "fake-password"))
    manifest = json.loads(raw)
    assert manifest["complete"] is True
    assert count == len(manifest["pages"]) == sum(requests.values())
    assert manifest["pages"] == {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob("*.bin")}
    assert page_id(SALES, {"$top": 100, "$skip": 0}) == page_id(SALES, {"$skip": 0, "$top": 100})
    assert page_id(SALES, {"$skip": 100}) != page_id(SALES, {"$skip": 0})


def test_replay_runs_tools_with_pagination_joins_and_balance(snapshot):
    folder, _, _, cases = snapshot

    async def run():
        async with replay(folder) as backend:
            context = await backend.context("offline-check", allow_demo_metrics=True)
            assert context.base_id == "local" and context.allowed_organization_ids == {ORG}
            for case in cases:
                _, intent = control(case.id)
                agent = AnalyticsAgent(CheckIntentPlanner(intent=intent), backend)
                result = await agent.arun(case.question, context, current_date=case.current_date,
                                          selected_organization_id=ORG)
                checks = grade(result, case.expect)
                assert checks["passed"], (result.error, checks)
                step, = result.results
                assert step["stats"]["pages"] == 2
                if case.id == "top":
                    assert step["stats"]["join_rows"] == TOP
                    assert step["stats"]["join_pages"] == 2
                    assert step["data"]["rows"][0] == {
                        "rank": 1, "counterparty_id": party(99),
                        "counterparty_name": "Контрагент 99", "value": "100.00",
                    }
                else:
                    assert step["sources"][0]["function"] == "Balance"

    asyncio.run(run())


def test_unrecorded_filter_fails_instead_of_reading_unfiltered_data_or_network(snapshot):
    folder, _, _, (top, _) = snapshot

    async def run():
        async with replay(folder) as backend:
            context = await backend.context("unrecorded", allow_demo_metrics=True)
            arguments = {**top.expect.arguments[0]["arguments"],
                         "period": {"start": "2025-01-02", "end_exclusive": "2025-02-01"}}
            with pytest.raises(BackendError) as error:
                await backend.call(top.expect.tools[0], arguments, context=context, timeout=5)
            assert error.value.code == "INCOMPLETE_DATA"

    asyncio.run(run())


@pytest.mark.parametrize(("fault", "code"), [
    ("missing", "INCOMPLETE_DATA"),
    ("corrupt", "INVALID_API_RESPONSE"),
    ("stale", "STALE_PLAN"),
])
def test_replay_checks_page_integrity_and_catalog_version_before_execution(snapshot, fault, code):
    folder, *_ = snapshot
    metadata = folder / (page_id("$metadata", None) + ".bin")
    if fault == "missing":
        metadata.unlink()
    elif fault == "corrupt":
        metadata.write_bytes(metadata.read_bytes() + b" ")
    else:
        path = folder / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["catalog_version"] = "previous.previous"
        path.write_text(json.dumps(manifest), encoding="utf-8")

    async def run():
        async with replay(folder) as backend:
            with pytest.raises(BackendError) as error:
                await backend.context("check")
            assert error.value.code == code
            assert not backend.calls

    asyncio.run(run())


@pytest.mark.parametrize("patch", [{"format": "onec-pages-v2"}, {"complete": False}, {"pages": {}}])
def test_replay_rejects_unknown_or_incomplete_snapshot_before_bootstrap(tmp_path, patch):
    manifest = {"format": "onec-pages-v1", "complete": True, "pages": {"page": "hash"}, **patch}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        ReplayBackend(tmp_path)
