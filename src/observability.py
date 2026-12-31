"""Lightweight observability primitives: request context, metrics and tracing IDs.

No third-party metrics dependency is required. Metrics are exposed in
Prometheus text format and span/request identifiers propagate through W3C
``traceparent`` headers and structured access logs.
"""

from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

REQUEST_ID_HEADER = "x-request-id"
TRACEPARENT_HEADER = "traceparent"
_EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")

_request_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "autocure_request_id", default=None)
_trace_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "autocure_trace_id", default=None)
_span_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "autocure_span_id", default=None)


def new_request_id() -> str:
    return uuid.uuid4().hex


def new_trace_id() -> str:
    return uuid.uuid4().hex


def new_span_id() -> str:
    return uuid.uuid4().hex[:16]


def get_request_id() -> Optional[str]:
    return _request_id.get()


def get_trace_id() -> Optional[str]:
    return _trace_id.get()


def get_span_id() -> Optional[str]:
    return _span_id.get()


def parse_traceparent(value: Optional[str]) -> Optional[str]:
    """Extract a valid W3C trace-id from a traceparent header."""
    if not isinstance(value, str):
        return None
    match = _TRACEPARENT_RE.fullmatch(value.strip().lower())
    if not match:
        return None
    trace_id = match.group(2)
    if trace_id == "0" * 32:
        return None
    return trace_id


def bind_request_context(request_id: Optional[str],
                         traceparent: Optional[str]):
    """Set request/trace contextvars; return previous values for reset."""
    return bind_trace_context(request_id, parse_traceparent(traceparent))


def bind_trace_context(request_id: Optional[str] = None,
                       trace_id: Optional[str] = None):
    """Bind stored request/trace identifiers for background/analysis work."""
    rid = (request_id if isinstance(request_id, str)
           and _EXTERNAL_ID_RE.fullmatch(request_id) else new_request_id())
    candidate_trace = trace_id.strip().lower() if isinstance(trace_id, str) else ""
    if not re.fullmatch(r"[0-9a-f]{32}", candidate_trace) or candidate_trace == "0" * 32:
        candidate_trace = new_trace_id()
    span_id = new_span_id()
    previous = (
        _request_id.set(rid),
        _trace_id.set(candidate_trace),
        _span_id.set(span_id),
    )
    return rid, candidate_trace, span_id, previous


def reset_request_context(previous) -> None:
    rid_token, trace_token, span_token = previous
    _request_id.reset(rid_token)
    _trace_id.reset(trace_token)
    _span_id.reset(span_token)


class JsonFormatter(logging.Formatter):
    """JSON log formatter including request and trace correlation fields."""

    _RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
        "message", "asctime",
    }

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = getattr(record, "request_id", None) or get_request_id()
        trace_id = getattr(record, "trace_id", None) or get_trace_id()
        if request_id:
            payload["request_id"] = request_id
        if trace_id:
            payload["trace_id"] = trace_id
        for key, value in record.__dict__.items():
            if key in self._RESERVED or key in payload or key.startswith("_"):
                continue
            try:
                json.dumps(value)
                payload[key] = value
            except (TypeError, ValueError):
                payload[key] = str(value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def json_logging_enabled() -> bool:
    return os.getenv("AUTOCURE_LOG_JSON", "").strip().lower() in {"1", "true", "yes", "on"}


def _access_logger() -> logging.Logger:
    """Return the configured ``autocure.access`` logger, honoring JSON mode."""
    access_logger = logging.getLogger("autocure.access")
    mode = "json" if json_logging_enabled() else "text"
    if getattr(access_logger, "_autocure_mode", None) != mode:
        from utils.logger import setup_colored_logger
        access_logger = setup_colored_logger("autocure.access")
        access_logger._autocure_mode = mode
    return access_logger


def _escape_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class MetricsRegistry:
    """Small thread-safe Prometheus-compatible counter/gauge/histogram store."""

    HISTOGRAM_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

    def __init__(self):
        self._lock = threading.Lock()
        self._counters: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], float] = defaultdict(float)
        self._gauges: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], float] = {}
        self._histograms: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], list] = {}
        self._help: Dict[str, Tuple[str, str]] = {}

    @staticmethod
    def _labels(labels: Optional[Mapping[str, Any]]) -> Tuple[Tuple[str, str], ...]:
        if not labels:
            return ()
        return tuple(sorted((str(k), str(v)) for k, v in labels.items()))

    @staticmethod
    def _key(name: str, labels: Optional[Mapping[str, Any]]):
        return name, MetricsRegistry._labels(labels)

    def describe(self, name: str, kind: str, help_text: str = "") -> None:
        with self._lock:
            self._help.setdefault(name, (kind, help_text))

    def inc(self, name: str, value: float = 1, labels: Optional[Mapping[str, Any]] = None) -> None:
        with self._lock:
            self._help.setdefault(name, ("counter", ""))
            self._counters[self._key(name, labels)] += float(value)

    def set_gauge(self, name: str, value: float, labels: Optional[Mapping[str, Any]] = None) -> None:
        with self._lock:
            self._help.setdefault(name, ("gauge", ""))
            self._gauges[self._key(name, labels)] = float(value)

    def observe(self, name: str, value: float, labels: Optional[Mapping[str, Any]] = None) -> None:
        value = max(0.0, float(value))
        with self._lock:
            self._help.setdefault(name, ("histogram", ""))
            bucket_key = self._key(name, labels)
            entry = self._histograms.get(bucket_key)
            if entry is None:
                # [bucket counts, sum, count]
                entry = [[0] * (len(self.HISTOGRAM_BUCKETS) + 1), 0.0, 0]
                self._histograms[bucket_key] = entry
            for idx, bound in enumerate(self.HISTOGRAM_BUCKETS):
                if value <= bound:
                    entry[0][idx] += 1
            entry[0][-1] += 1
            entry[1] += value
            entry[2] += 1

    def counter_value(self, name: str, labels: Optional[Mapping[str, Any]] = None) -> float:
        with self._lock:
            return self._counters.get(self._key(name, labels), 0.0)

    def gauge_value(self, name: str, labels: Optional[Mapping[str, Any]] = None) -> Optional[float]:
        with self._lock:
            return self._gauges.get(self._key(name, labels))

    def histogram_count(self, name: str, labels: Optional[Mapping[str, Any]] = None) -> int:
        with self._lock:
            entry = self._histograms.get(self._key(name, labels))
            return int(entry[2]) if entry else 0

    def clear(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._histograms.clear()
            self._help.clear()

    @staticmethod
    def _render_labels(labels: Tuple[Tuple[str, str], ...], extra: Optional[Tuple[str, str]] = None) -> str:
        items = list(labels)
        if extra:
            items.append(extra)
        if not items:
            return ""
        return "{" + ",".join(f'{k}="{_escape_label(v)}"' for k, v in items) + "}"

    def render(self) -> str:
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            histograms = {k: [list(v[0]), v[1], v[2]] for k, v in self._histograms.items()}
            help_map = dict(self._help)

        lines: list[str] = []
        names = []
        seen = set()
        for name in list(help_map) + [k[0] for k in counters] + [k[0] for k in gauges] + [k[0] for k in histograms]:
            if name not in seen:
                seen.add(name)
                names.append(name)
        for name in sorted(names):
            kind, help_text = help_map.get(name, ("counter", ""))
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")
            if kind == "counter":
                for (metric_name, labels), value in sorted(counters.items()):
                    if metric_name != name:
                        continue
                    lines.append(f"{name}{self._render_labels(labels)} {value}")
            elif kind == "gauge":
                for (metric_name, labels), value in sorted(gauges.items()):
                    if metric_name != name:
                        continue
                    lines.append(f"{name}{self._render_labels(labels)} {value}")
            else:
                for (metric_name, labels), (bucket_counts, total, count) in sorted(histograms.items()):
                    if metric_name != name:
                        continue
                    cumulative = 0
                    for idx, bound in enumerate(self.HISTOGRAM_BUCKETS):
                        cumulative = bucket_counts[idx]
                        lines.append(
                            f"{name}_bucket{self._render_labels(labels, ('le', str(bound)))} {cumulative}"
                        )
                    lines.append(
                        f"{name}_bucket{self._render_labels(labels, ('le', '+Inf'))} {bucket_counts[-1]}"
                    )
                    lines.append(f"{name}_sum{self._render_labels(labels)} {total}")
                    lines.append(f"{name}_count{self._render_labels(labels)} {count}")
        return "\n".join(lines) + ("\n" if lines else "")


metrics = MetricsRegistry()


def observe_http_request(method: str, path: str, status: int, duration: float) -> None:
    labels = {"method": method, "path": path, "status": str(status)}
    metrics.inc("autocure_http_requests_total", 1, labels)
    metrics.observe("autocure_http_request_duration_seconds", duration, {
        "method": method, "path": path,
    })


def observe_ws_connection(event: str, active: Optional[int] = None) -> None:
    event = event if event in {"connected", "disconnected", "rejected"} else "other"
    metrics.inc("autocure_ws_connections_total", 1, {"event": event})
    if active is not None:
        metrics.set_gauge("autocure_ws_active_connections", max(0, int(active)))


def observe_incident(event: str, severity: str = "unknown") -> None:
    event = event if event in {"created", "updated"} else "other"
    severity = severity if severity in {"low", "medium", "high", "critical"} else "unknown"
    metrics.inc("autocure_incidents_total", 1,
                {"event": event, "severity": severity})


def observe_analysis(status: str) -> None:
    status = status if status in {"completed", "skipped", "failed"} else "other"
    metrics.inc("autocure_analysis_total", 1, {"status": status})


def observe_job(kind: str, status: str, duration: float) -> None:
    allowed_kinds = {
        "publish_review", "analyze_log", "review_branch", "review_pr",
        "review_commit", "checkout_attach", "checkout_pull",
    }
    kind = kind if kind in allowed_kinds else "other"
    status = (status if status in {"completed", "skipped", "failed", "lease_lost"}
              else "other")
    metrics.inc("autocure_jobs_total", 1, {"kind": kind, "status": status})
    metrics.observe("autocure_job_duration_seconds", duration,
                    {"kind": kind, "status": status})


def _cost_rate(name: str) -> float:
    try:
        value = float(os.getenv(name, "0") or 0)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value >= 0 else 0.0


def ai_cost_total() -> float:
    with metrics._lock:
        return sum(
            value for (name, _labels), value in metrics._counters.items()
            if name == "autocure_ai_cost_usd_total"
        )


def observe_ai_usage(provider: str, model: str, *, duration: float = 0.0,
                     prompt_tokens: int = 0, completion_tokens: int = 0,
                     success: bool = True) -> None:
    labels = {"provider": provider or "unknown", "model": model or "unknown"}
    metrics.inc("autocure_ai_requests_total", 1,
                {**labels, "status": "ok" if success else "error"})
    if duration:
        metrics.observe("autocure_ai_request_duration_seconds", duration, labels)
    if prompt_tokens or completion_tokens:
        metrics.inc("autocure_ai_tokens_total", prompt_tokens,
                    {**labels, "kind": "input"})
        metrics.inc("autocure_ai_tokens_total", completion_tokens,
                    {**labels, "kind": "output"})
        input_rate = _cost_rate("AUTOCURE_AI_INPUT_COST_PER_1K")
        output_rate = _cost_rate("AUTOCURE_AI_OUTPUT_COST_PER_1K")
        cost = ((prompt_tokens / 1000.0) * input_rate
                + (completion_tokens / 1000.0) * output_rate)
        if math.isfinite(cost) and cost >= 0:
            metrics.inc("autocure_ai_cost_usd_total", cost, labels)


@contextmanager
def tracked_span(name: str, labels: Optional[Mapping[str, Any]] = None):
    """Minimal span wrapper recording duration and preserving request context."""
    start = time.perf_counter()
    span_id = new_span_id()
    span_token = _span_id.set(span_id)
    try:
        yield {
            "trace_id": get_trace_id(),
            "span_id": span_id,
            "request_id": get_request_id(),
            "name": name,
        }
    finally:
        _span_id.reset(span_token)
        duration = time.perf_counter() - start
        metrics.observe("autocure_operation_duration_seconds", duration,
                        {"operation": name, **(dict(labels) if labels else {})})


class ObservabilityMiddleware:
    """ASGI middleware: request IDs, trace IDs, metrics, structured access logs."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _method_label(method: Any) -> str:
        method = str(method or "GET").upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
            return "OTHER"
        return method

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        rid, trace_id, span_id, previous = bind_request_context(
            headers.get(REQUEST_ID_HEADER), headers.get(TRACEPARENT_HEADER))
        start = time.perf_counter()
        status_holder = {"status": 500}
        route_path = {"value": "unmatched"}

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                status_holder["status"] = int(message.get("status", 200))
                resp_headers = list(message.get("headers", []))
                resp_headers.append((b"x-request-id", rid.encode("latin-1")))
                resp_headers.append((b"x-trace-id", trace_id.encode("latin-1")))
                message = {**message, "headers": resp_headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration = time.perf_counter() - start
            method = self._method_label(scope.get("method", "GET"))
            try:
                route = scope.get("route")
                path_label = getattr(route, "path", None) or route_path["value"]
                if not isinstance(path_label, str) or len(path_label) > 128:
                    path_label = "unmatched"
                observe_http_request(method, path_label,
                                     status_holder["status"], duration)
                if json_logging_enabled():
                    _access_logger().info(
                        "http_request",
                        extra={
                            "event": "http_request",
                            "request_id": rid,
                            "trace_id": trace_id,
                            "span_id": span_id,
                            "method": method,
                            "path": str(scope.get("path", ""))[:512],
                            "route": path_label,
                            "status": status_holder["status"],
                            "duration_ms": round(duration * 1000, 3),
                        },
                    )
            except Exception:
                pass
            finally:
                reset_request_context(previous)


def prometheus_payload() -> str:
    return metrics.render()


def metrics_summary() -> Dict[str, Any]:
    """Small JSON-friendly snapshot used by API status endpoints."""
    with metrics._lock:
        http_total = sum(v for (name, _), v in metrics._counters.items()
                         if name == "autocure_http_requests_total")
        ai_total = sum(v for (name, _), v in metrics._counters.items()
                       if name == "autocure_ai_requests_total")
        tokens = sum(v for (name, labels), v in metrics._counters.items()
                     if name == "autocure_ai_tokens_total")
        cost = sum(v for (name, _), v in metrics._counters.items()
                   if name == "autocure_ai_cost_usd_total")
    return {
        "http_requests": http_total,
        "ai_requests": ai_total,
        "ai_tokens": tokens,
        "ai_cost_usd": round(cost, 6),
    }
