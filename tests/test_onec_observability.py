"""Проверки счётчиков процесса и безопасных журналов на локальном транспорте 1С."""

import asyncio
import gzip
import json
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from services.onec_data.main import create_app
from tests.test_onec_cash_balance import CashBalanceFixture
from tests.test_onec_sales import ORG, RANKING
from tools import BackendError


def samples(text):
    return {name: float(value) for name, value in
            (line.rsplit(" ", 1) for line in text.splitlines() if not line.startswith("#"))}


class ObservabilityTests(CashBalanceFixture):
    async def metrics(self):
        response = await self.backend.http.get("/metrics")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "text/plain; version=0.0.4; charset=utf-8")
        self.assertTrue(response.text.endswith("\n"))
        return samples(response.text)

    async def test_token_is_required_and_only_known_endpoints_are_exported(self):
        token = "private-internal-token"
        self.reader.settings.onec_data_token = SecretStr(token)
        http = self.backend.http
        self.assertEqual((await http.get("/health")).json()["version"], "0.8.0")
        self.assertEqual((await http.get("/metrics")).status_code, 401)
        self.assertEqual((await http.get("/metrics", headers={"X-Internal-Token": "other"})).status_code, 401)
        self.assertEqual((await http.get("/v1/bootstrap")).status_code, 401)
        self.assertEqual((await http.post("/v1/call", json={})).status_code, 401)
        http.headers["X-Internal-Token"] = token
        with self.assertLogs("onec_data", level="INFO") as captured:
            await http.get("/unknown/hidden-url?arg=private-query")
            response = await http.get("/metrics", headers={"X-Request-ID": "private-correlation-id"})
        self.assertNotIn("hidden-url", "".join(captured.output))
        for value in (token, "private-correlation-id", "hidden-url", "private-query", "/metrics", "/health"):
            self.assertNotIn(value, response.text)
        values = samples(response.text)
        for route in ("/v1/bootstrap", "/v1/call"):
            for name in ("errors_total", "requests_total"):
                self.assertEqual(values[f'onec_data_http_{name}{{route="{route}"}}'], 1)
        self.assertEqual(values["onec_data_upstream_requests_total"], 0)
        self.assertFalse(self.requests)

    async def test_retry_includes_error_body_and_decoded_success_without_double_counting(self):
        context = await self.context()
        before = await self.metrics()
        self.reader.settings.odata_max_retries = 1
        self.reader.settings.odata_retry_backoff_seconds = 0
        failed = b"private-error-body"
        decoded = b'{"value":[]}'
        responses = [
            httpx.Response(503, content=failed),
            httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(decoded)),
        ]
        with patch.object(self.reader.http, "get", side_effect=responses), self.assertLogs("onec_data") as captured:
            result = await self.backend.call("resolve_dimension", {"dimension": "counterparty", "query": "private-name"},
                                             context=context, timeout=5)
        logs = [json.loads(record.getMessage()) for record in captured.records]
        self.assertEqual([item["upstream_bytes"] for item in logs if item["event"] == "odata_request"],
                         [len(failed), len(decoded)])
        summary, = [item for item in logs if item["event"] == "data_request"]
        after = await self.metrics()
        for key, expected in (("upstream_requests", 2), ("upstream_retries", 1),
                              ("upstream_bytes", len(failed) + len(decoded))):
            self.assertEqual(result.stats[key], expected)
            self.assertEqual(summary[key], expected)
            self.assertEqual(after[f"onec_data_{key}_total"] - before[f"onec_data_{key}_total"], expected)
        self.assertAlmostEqual(after["onec_data_upstream_duration_seconds_total"]
                               - before["onec_data_upstream_duration_seconds_total"], result.stats["upstream_ms"] / 1000)
        for value in ("private-error-body", "private-name", ORG):
            self.assertNotIn(value, "".join(captured.output))

    async def test_failed_requests_count_completed_bodies_and_transport_failures(self):
        context = await self.context()
        before = await self.metrics()
        body = b"private-upstream-body"
        with patch.object(self.reader.http, "get", side_effect=[
                httpx.Response(401, content=body), httpx.ReadTimeout("private-network-message")]):
            with self.assertLogs("onec_data") as captured:
                for code in ("ODATA_AUTH", "TIMEOUT"):
                    with self.assertRaises(BackendError) as caught:
                        await self.calculate_cash(context=context)
                    self.assertEqual(caught.exception.code, code)
        self.assertNotIn("private-", "".join(captured.output))
        after = await self.metrics()
        self.assertEqual(after["onec_data_upstream_bytes_total"] - before["onec_data_upstream_bytes_total"], len(body))
        self.assertEqual(after["onec_data_upstream_requests_total"] - before["onec_data_upstream_requests_total"], 2)
        self.assertEqual(after['onec_data_http_errors_total{route="/v1/call"}'], 2)
        self.assertEqual(after["onec_data_rows_total"], 0)
        self.assertEqual(after["onec_data_balance_cache_misses_total"], 0)

    async def test_cache_rows_joins_duration_and_isolation_between_applications(self):
        context = await self.context()
        initial = await self.metrics()
        cold = await self.calculate_cash(context=context)
        hot = await self.calculate_cash(context=context)
        ranking = await self.calculate(RANKING, context=context, limit=2)
        self.assertGreater(cold.stats["upstream_bytes"], 0)
        self.assertEqual(hot.stats["upstream_bytes"], 0)
        self.assertGreater(ranking.stats["join_rows"], 0)
        response = await self.backend.http.get("/metrics")
        for forbidden in (ORG, "Альфа", "sales-test", "85.25", self.service.catalog.digest):
            self.assertNotIn(forbidden, response.text)
        values = samples(response.text)
        self.assertEqual(values["onec_data_rows_total"], sum(r.stats["rows"] for r in (cold, hot, ranking)))
        self.assertEqual(values["onec_data_join_rows_total"], ranking.stats["join_rows"])
        self.assertEqual(values["onec_data_balance_cache_hits_total"], 1)
        self.assertEqual(values["onec_data_balance_cache_misses_total"], 1)
        self.assertEqual(values["onec_data_upstream_bytes_total"], initial["onec_data_upstream_bytes_total"]
                         + cold.stats["upstream_bytes"] + ranking.stats["upstream_bytes"])
        for route, count in (("/v1/bootstrap", 1), ("/v1/call", 3)):
            self.assertEqual(values[f'onec_data_http_requests_total{{route="{route}"}}'], count)
            self.assertEqual(values[f'onec_data_http_errors_total{{route="{route}"}}'], 0)
            name = "onec_data_http_request_duration_seconds"
            self.assertEqual(values[f'{name}_count{{route="{route}"}}'], count)
            self.assertGreater(values[f'{name}_sum{{route="{route}"}}'], 0)
            buckets = [v for k, v in values.items() if k.startswith(f'{name}_bucket{{route="{route}",')]
            self.assertEqual(buckets, sorted(buckets))
            self.assertEqual(values[f'{name}_bucket{{route="{route}",le="+Inf"}}'], count)
        other = create_app(self.service)
        async with other.router.lifespan_context(other):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=other), base_url="http://test.invalid") as client:
                self.assertFalse(any(samples((await client.get("/metrics")).text).values()))
        self.assertEqual(values, await self.metrics())

    async def test_background_refresh_counts_upstream_only(self):
        self.reader.settings.onec_metadata_refresh_seconds = 0.01
        original = self.service.snapshot

        async def once(**kwargs):
            self.reader.settings.onec_metadata_refresh_seconds = 0
            return await original(**kwargs)

        app = create_app(self.service)
        with patch.object(self.service, "snapshot", once):
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(app.state.metadata_refresh_task, timeout=2)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test.invalid") as client:
                    values = samples((await client.get("/metrics")).text)
        self.assertGreater(values["onec_data_upstream_bytes_total"], 0)
        self.assertEqual(values["onec_data_upstream_requests_total"], len(self.requests))
        self.assertFalse(any(v for k, v in values.items() if k.startswith("onec_data_http_")))
