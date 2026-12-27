"""OpenTelemetry tracing, structured JSON logging, and Prometheus metrics."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from scraper.db import get_table_counts

_logger = logging.getLogger(__name__)

_TRACKED_TABLES = (
    "icd10_fy2027_rules",
    "icd10_fy2027_changes",
    "hcpcs_billing",
    "medical_terminology",
    "icd10_diagnosis",
)

_STANDARD_LOG_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)

REGISTRY = CollectorRegistry()

HTTP_REQUESTS_TOTAL = Counter(
    "medcode_http_requests_total",
    "Total HTTP requests processed by medcode-pipeline.",
    ["method", "route", "status_code"],
    registry=REGISTRY,
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "medcode_http_request_duration_seconds",
    "HTTP request duration in seconds.",
    ["method", "route"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0),
    registry=REGISTRY,
)

CLAIMS_SCRUBBED_TOTAL = Counter(
    "medcode_claims_scrubbed_total",
    "Total claims scrubbed by claim status.",
    ["claim_status"],
    registry=REGISTRY,
)
CLAIMS_SCRUBBED_TOTAL.labels(claim_status="PASS")
CLAIMS_SCRUBBED_TOTAL.labels(claim_status="FAIL")

EXCLUDES1_CONFLICTS_TOTAL = Counter(
    "medcode_excludes1_conflicts_total",
    "Total Excludes1 conflict pairs caught across scrubbed claims.",
    registry=REGISTRY,
)

CODE_FIRST_VIOLATIONS_TOTAL = Counter(
    "medcode_code_first_violations_total",
    "Total Code First sequencing violations caught across scrubbed claims.",
    registry=REGISTRY,
)

FTS_SEARCH_DURATION_SECONDS = Histogram(
    "medcode_fts_search_duration_seconds",
    "Latency of SQLite FTS5 ICD-10-CM searches in seconds.",
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
    registry=REGISTRY,
)

HYBRID_SEARCH_DURATION_SECONDS = Histogram(
    "medcode_hybrid_search_duration_seconds",
    "Latency of 3-signal Hybrid RRF ICD-10-CM searches in seconds.",
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
    registry=REGISTRY,
)

DATASET_ROWS = Gauge(
    "medcode_dataset_rows",
    "Row count per SQLite dataset table.",
    ["table"],
    registry=REGISTRY,
)

DATA_HEALTH_SCORE = Gauge(
    "medcode_data_health_score",
    "Latest Data Health & Quality Gate score (0-100).",
    registry=REGISTRY,
)

DATASET_FRESHNESS_TIMESTAMP_SECONDS = Gauge(
    "medcode_dataset_freshness_timestamp_seconds",
    "Unix timestamp of latest health report generated_at or SQLite DB mtime.",
    registry=REGISTRY,
)

ETL_LAST_SYNC_TIMESTAMP_SECONDS = Gauge(
    "medcode_etl_last_sync_timestamp_seconds",
    "Unix timestamp of finished_at from the latest atomic ETL sync_metadata.json.",
    registry=REGISTRY,
)

ETL_LAST_SYNC_DURATION_SECONDS = Gauge(
    "medcode_etl_last_sync_duration_seconds",
    "Duration in seconds of the latest atomic ETL sync.",
    registry=REGISTRY,
)

ETL_LAST_SYNC_SUCCESS = Gauge(
    "medcode_etl_last_sync_success",
    "1.0 if the latest atomic ETL sync succeeded, 0.0 otherwise.",
    registry=REGISTRY,
)

ETL_LAST_SYNC_ROW_DELTA = Gauge(
    "medcode_etl_last_sync_row_delta",
    "Net row count delta per table from the latest atomic ETL sync.",
    ["table"],
    registry=REGISTRY,
)

_TRACER_PROVIDER: TracerProvider | None = None


def get_trace_context() -> tuple[str | None, str | None]:
    """Return active (trace_id, span_id) hex strings, or (None, None) when inactive."""
    span = trace.get_current_span()
    if span is None:
        return None, None
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid:
        return None, None
    return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"


def setup_telemetry(app: FastAPI) -> TracerProvider:
    """Configure OpenTelemetry tracing and instrument the FastAPI application safely."""
    global _TRACER_PROVIDER

    if _TRACER_PROVIDER is None:
        existing_provider = trace.get_tracer_provider()
        if isinstance(existing_provider, TracerProvider):
            provider = existing_provider
        else:
            resource = Resource(
                attributes={
                    "service.name": "medcode-pipeline",
                    "service.version": "1.0.0",
                }
            )
            provider = TracerProvider(resource=resource)
            if os.environ.get("OTEL_CONSOLE_EXPORT", "").strip().lower() == "true":
                provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
            trace.set_tracer_provider(provider)
        _TRACER_PROVIDER = provider

    if not getattr(app.state, "_otel_instrumented", False):
        FastAPIInstrumentor.instrument_app(
            app,
            excluded_urls="/metrics",
            tracer_provider=_TRACER_PROVIDER,
        )
        app.state._otel_instrumented = True

    return _TRACER_PROVIDER


def get_tracer(name: str = "medcode-pipeline") -> trace.Tracer:
    """Return an OpenTelemetry tracer for creating custom spans."""
    return trace.get_tracer(name)


class JsonLogFormatter(logging.Formatter):
    """Format log records as single-line structured JSON with OpenTelemetry trace context."""

    def format(self, record: logging.LogRecord) -> str:
        trace_id, span_id = get_trace_context()
        ts = datetime.fromtimestamp(record.created, tz=UTC).isoformat().replace("+00:00", "Z")
        payload: dict[str, Any] = {
            "timestamp": ts,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "trace_id": trace_id,
            "span_id": span_id,
        }

        for key, value in record.__dict__.items():
            if key not in _STANDARD_LOG_ATTRS and not key.startswith("_"):
                payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def configure_json_logging(level: int | str | None = None) -> logging.Logger:
    """Attach a single-line JSON formatter handler to the root logger idempotently."""
    root = logging.getLogger()
    resolved_level = level if level is not None else os.environ.get("LOG_LEVEL", "INFO")
    root.setLevel(resolved_level)

    has_json_handler = any(
        isinstance(handler.formatter, JsonLogFormatter) for handler in root.handlers
    )
    if not has_json_handler:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        root.addHandler(handler)

    return logging.getLogger("medcode.api")


def refresh_dataset_gauges(
    db_path: Path | str,
    health_report_path: Path | str | None = None,
    sync_metadata_path: Path | str | None = None,
) -> None:
    """Refresh read-only dataset row, health score, freshness, and ETL sync Prometheus gauges."""
    db_file = Path(db_path)
    report_file = (
        Path(health_report_path)
        if health_report_path is not None
        else db_file.parent / "health_report.json"
    )
    metadata_file = (
        Path(sync_metadata_path)
        if sync_metadata_path is not None
        else db_file.parent / "sync_metadata.json"
    )

    counts: dict[str, int] = {}
    db_mtime = 0.0
    if db_file.exists():
        try:
            db_mtime = db_file.stat().st_mtime
        except OSError as exc:
            _logger.debug("Unable to stat SQLite DB %s: %s", db_file, exc)

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            counts = get_table_counts(conn)
        except sqlite3.Error as exc:
            _logger.debug("Unable to read table counts from %s: %s", db_file, exc)
        finally:
            if conn is not None:
                conn.close()

    for table in _TRACKED_TABLES:
        DATASET_ROWS.labels(table=table).set(counts.get(table, 0))

    health_score = 0.0
    report_ts = 0.0
    if report_file.exists():
        try:
            payload = json.loads(report_file.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                health_score = float(payload.get("health_score", 0.0))
                raw_ts = payload.get("generated_at")
                if isinstance(raw_ts, str) and raw_ts.strip():
                    report_ts = datetime.fromisoformat(
                        raw_ts.strip().replace("Z", "+00:00")
                    ).timestamp()
        except (OSError, ValueError, TypeError) as exc:
            _logger.debug("Unable to parse health report %s: %s", report_file, exc)
            health_score = 0.0
            report_ts = 0.0

    DATA_HEALTH_SCORE.set(health_score)
    DATASET_FRESHNESS_TIMESTAMP_SECONDS.set(max(report_ts, db_mtime))

    sync_ts = 0.0
    sync_duration = 0.0
    sync_success = 0.0
    row_deltas: dict[str, Any] = {}
    if metadata_file.exists():
        try:
            meta_payload = json.loads(metadata_file.read_text(encoding="utf-8"))
            if isinstance(meta_payload, dict):
                raw_finished = meta_payload.get("finished_at")
                if isinstance(raw_finished, str) and raw_finished.strip():
                    sync_ts = datetime.fromisoformat(
                        raw_finished.strip().replace("Z", "+00:00")
                    ).timestamp()
                sync_duration = float(meta_payload.get("duration_seconds", 0.0))
                sync_success = 1.0 if meta_payload.get("status") == "success" else 0.0
                raw_deltas = meta_payload.get("row_deltas")
                if isinstance(raw_deltas, dict):
                    row_deltas = raw_deltas
        except (OSError, ValueError, TypeError) as exc:
            _logger.debug("Unable to parse sync metadata %s: %s", metadata_file, exc)
            sync_ts = 0.0
            sync_duration = 0.0
            sync_success = 0.0
            row_deltas = {}

    ETL_LAST_SYNC_TIMESTAMP_SECONDS.set(sync_ts)
    ETL_LAST_SYNC_DURATION_SECONDS.set(sync_duration)
    ETL_LAST_SYNC_SUCCESS.set(sync_success)
    for table in _TRACKED_TABLES:
        raw_delta = row_deltas.get(table, 0)
        try:
            delta_val = float(raw_delta)
        except (ValueError, TypeError):
            delta_val = 0.0
        ETL_LAST_SYNC_ROW_DELTA.labels(table=table).set(delta_val)
