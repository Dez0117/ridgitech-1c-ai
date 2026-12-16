"""Контекст запроса и журнал без учётных данных и содержимого базы."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import time


logger = logging.getLogger("onec_data")
ROUTES = ("/v1/bootstrap", "/v1/call")
LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 15, 30, 60)


@dataclass
class EndpointTotals:
    requests: int = 0
    errors: int = 0
    seconds: float = 0.0
    buckets: list[int] = field(default_factory=lambda: [0] * len(LATENCY_BUCKETS))


class ServiceMetrics:
    """Счётчики одного приложения. Изменение и чтение выполняются в его цикле событий без ожидания."""

    def __init__(self):
        self.http = {route: EndpointTotals() for route in ROUTES}
        self.totals = dict.fromkeys((
            "upstream_requests", "upstream_retries", "upstream_bytes", "upstream_duration_seconds",
            "balance_cache_hits", "balance_cache_misses", "rows", "join_rows",
        ), 0)

    def observe_upstream(self, metrics):
        for key in ("upstream_requests", "upstream_retries", "upstream_bytes"):
            self.totals[key] += metrics[key]
        self.totals["upstream_duration_seconds"] += metrics["upstream_ms"] / 1000

    def observe_request(self, route, status, seconds, stats):
        if route not in self.http:
            return
        endpoint = self.http[route]
        endpoint.requests += 1
        endpoint.errors += int(status >= 400)
        endpoint.seconds += seconds
        for index, limit in enumerate(LATENCY_BUCKETS):
            endpoint.buckets[index] += int(seconds <= limit)
        if route == "/v1/call" and 200 <= status < 300:
            self.totals["rows"] += stats.get("rows", 0)
            self.totals["join_rows"] += stats.get("join_rows", 0)
            if "cache_hit" in stats:
                key = "balance_cache_hits" if stats["cache_hit"] else "balance_cache_misses"
                self.totals[key] += 1

    def render(self):
        """Текстовый формат Prometheus 0.0.4. Метки ограничены двумя маршрутами и границами гистограммы."""
        lines = []
        for key in ("requests", "errors"):
            name = f"onec_data_http_{key}_total"
            lines.append(f"# TYPE {name} counter")
            for route, endpoint in self.http.items():
                lines.append(f'{name}{{route="{route}"}} {getattr(endpoint, key)}')
        name = "onec_data_http_request_duration_seconds"
        lines.append(f"# TYPE {name} histogram")
        for route, endpoint in self.http.items():
            for limit, count in zip(LATENCY_BUCKETS, endpoint.buckets):
                lines.append(f'{name}_bucket{{route="{route}",le="{limit}"}} {count}')
            lines.append(f'{name}_bucket{{route="{route}",le="+Inf"}} {endpoint.requests}')
            lines.append(f'{name}_sum{{route="{route}"}} {endpoint.seconds}')
            lines.append(f'{name}_count{{route="{route}"}} {endpoint.requests}')
        for key, value in self.totals.items():
            name = f"onec_data_{key}_total"
            lines.extend((f"# TYPE {name} counter", f"{name} {value}"))
        return "\n".join(lines) + "\n"


@dataclass
class RequestTrace:
    request_id: str
    deadline: float
    started: float = field(default_factory=time.monotonic)
    metrics: dict = field(default_factory=lambda: {
        "upstream_requests": 0, "upstream_retries": 0, "upstream_ms": 0.0, "upstream_bytes": 0,
    })


current_trace = ContextVar("onec_request_trace", default=None)


@contextmanager
def request_scope(request_id, timeout, *, collector: ServiceMetrics | None = None):
    # Только внешний контекст HTTP-запроса или фонового обновления передаёт накопитель приложения.
    parent = current_trace.get() if collector is None else None
    deadline = time.monotonic() + timeout
    trace = RequestTrace(request_id, min(deadline, parent.deadline) if parent else deadline)
    if parent:
        trace.started, trace.metrics = parent.started, parent.metrics
    token = current_trace.set(trace)
    try:
        yield trace
    finally:
        current_trace.reset(token)
        if collector is not None:
            collector.observe_upstream(trace.metrics)


def log_event(event, **fields):
    trace = current_trace.get()
    logger.info(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(), "event": event,
                           "request_id": trace.request_id if trace else None, **fields}, ensure_ascii=False))


def configure_logging():
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
