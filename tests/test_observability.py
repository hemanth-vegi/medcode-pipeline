"""Unit and integration tests for OpenTelemetry tracing, JSON logs, and Prometheus metrics."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from api.app import app
from api.observability import (
    REGISTRY,
    JsonLogFormatter,
    get_tracer,
    refresh_dataset_gauges,
)
from scraper.db import (
    get_connection,
    init_db,
    rebuild_fy2027_fts_index,
    upsert_fy2027_rules,
    upsert_hcpcs_records,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX_16_RE = re.compile(r"^[0-9a-f]{16}$")


@pytest.fixture()
def obs_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "test_obs.db"
    conn = get_connection(db_path)
    try:
        init_db(conn)
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "B20",
                    "code_nodot": "B20",
                    "is_billable": 1,
                    "short_description": "HIV disease",
                    "long_description": "Human immunodeficiency virus [HIV] disease",
                    "chapter_desc": "Infectious",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "asymptomatic HIV infection status (Z21)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-25T00:00:00Z",
                },
                {
                    "code": "Z21",
                    "code_nodot": "Z21",
                    "is_billable": 1,
                    "short_description": "Asymptomatic HIV",
                    "long_description": (
                        "Asymptomatic human immunodeficiency virus [HIV] infection status"
                    ),
                    "chapter_desc": "Factors",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "HIV disease (B20)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-25T00:00:00Z",
                },
                {
                    "code": "Z20.6",
                    "code_nodot": "Z206",
                    "is_billable": 1,
                    "short_description": "Contact w HIV",
                    "long_description": "Contact with and exposure to HIV",
                    "chapter_desc": "Factors",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-25T00:00:00Z",
                },
                {
                    "code": "M67.A02",
                    "code_nodot": "M67A02",
                    "is_billable": 1,
                    "short_description": "Plantar fasciitis, left foot",
                    "long_description": "Plantar fasciitis, left foot",
                    "chapter_desc": "Musculoskeletal",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-25T00:00:00Z",
                },
            ],
        )
        upsert_hcpcs_records(
            conn,
            [
                {
                    "code": "G0432",
                    "description": "Eia hiv-1/hiv-2 screen",
                    "fetched_at": "2026-12-25T00:00:00Z",
                }
            ],
        )
        rebuild_fy2027_fts_index(conn)
    finally:
        conn.close()

    report_path = tmp_path / "health_report.json"
    report_path.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-25T17:19:40Z",
                "health_score": 100.0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MEDCODE_DB_PATH", str(db_path))
    return db_path


def _metric_value(name: str, labels: dict[str, str] | None = None) -> float:
    value = REGISTRY.get_sample_value(name, labels or {})
    return float(value) if value is not None else 0.0


def test_metrics_endpoint_exposes_all_custom_families(obs_db: Path, tmp_path: Path) -> None:
    client = TestClient(app)
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]

    expected_families = (
        "medcode_http_requests_total",
        "medcode_http_request_duration_seconds",
        "medcode_claims_scrubbed_total",
        "medcode_excludes1_conflicts_total",
        "medcode_code_first_violations_total",
        "medcode_fts_search_duration_seconds",
        "medcode_hybrid_search_duration_seconds",
        "medcode_dataset_rows",
        "medcode_data_health_score",
        "medcode_dataset_freshness_timestamp_seconds",
    )
    for family in expected_families:
        assert family in resp.text, f"Missing Prometheus metric family: {family}"

    assert _metric_value("medcode_dataset_rows", {"table": "icd10_fy2027_rules"}) == 4.0
    assert _metric_value("medcode_data_health_score") == 100.0
    assert _metric_value("medcode_dataset_freshness_timestamp_seconds") > 0.0

    # Ensure missing DB and health report do not raise and reset health score to 0.
    refresh_dataset_gauges(tmp_path / "missing.db", tmp_path / "missing_report.json")
    assert _metric_value("medcode_dataset_rows", {"table": "icd10_fy2027_rules"}) == 0.0
    assert _metric_value("medcode_data_health_score") == 0.0
    assert _metric_value("medcode_dataset_freshness_timestamp_seconds") == 0.0


def test_search_and_scrub_record_metrics_and_trace_header(obs_db: Path) -> None:
    client = TestClient(app)

    before_fts_count = _metric_value("medcode_fts_search_duration_seconds_count")
    before_pass = _metric_value("medcode_claims_scrubbed_total", {"claim_status": "PASS"})
    before_fail = _metric_value("medcode_claims_scrubbed_total", {"claim_status": "FAIL"})
    before_conflicts = _metric_value("medcode_excludes1_conflicts_total")

    search_resp = client.get("/v1/icd10/search?q=plantar+fasciitis")
    assert search_resp.status_code == 200
    assert _HEX_32_RE.fullmatch(search_resp.headers.get("x-trace-id", ""))

    fail_resp = client.post(
        "/v1/claims/scrub",
        json={"icd10_codes": ["B20", "Z21"], "hcpcs_codes": ["G0432"]},
    )
    assert fail_resp.status_code == 200
    assert fail_resp.json()["claim_status"] == "FAIL"
    assert _HEX_32_RE.fullmatch(fail_resp.headers.get("x-trace-id", ""))

    pass_resp = client.post(
        "/v1/claims/scrub",
        json={"icd10_codes": ["M67.A02"], "hcpcs_codes": ["G0432"]},
    )
    assert pass_resp.status_code == 200
    assert pass_resp.json()["claim_status"] == "PASS"

    csv_payload = b"claim_id,icd10_codes,hcpcs_codes\nC1,B20; Z21,G0432\nC2,M67.A02,G0432\n"
    csv_resp = client.post(
        "/v1/claims/scrub-csv",
        files={"file": ("claims.csv", csv_payload, "text/csv")},
    )
    assert csv_resp.status_code == 200
    assert _HEX_32_RE.fullmatch(csv_resp.headers.get("x-trace-id", ""))

    assert _metric_value("medcode_fts_search_duration_seconds_count") == before_fts_count + 1.0
    assert (
        _metric_value("medcode_claims_scrubbed_total", {"claim_status": "PASS"})
        == before_pass + 2.0
    )
    assert (
        _metric_value("medcode_claims_scrubbed_total", {"claim_status": "FAIL"})
        == before_fail + 2.0
    )
    assert _metric_value("medcode_excludes1_conflicts_total") == before_conflicts + 2.0


def test_json_log_formatter_with_and_without_active_span() -> None:
    formatter = JsonLogFormatter()

    record_no_span = logging.LogRecord(
        name="medcode.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello world",
        args=(),
        exc_info=None,
    )
    payload_no_span = json.loads(formatter.format(record_no_span))
    assert payload_no_span["level"] == "INFO"
    assert payload_no_span["logger"] == "medcode.test"
    assert payload_no_span["message"] == "hello world"
    assert payload_no_span["trace_id"] is None
    assert payload_no_span["span_id"] is None
    assert payload_no_span["timestamp"].endswith("Z")

    with get_tracer().start_as_current_span("test.span"):
        record_with_span = logging.LogRecord(
            name="medcode.api",
            level=logging.INFO,
            pathname=__file__,
            lineno=2,
            msg="http_request",
            args=(),
            exc_info=None,
        )
        record_with_span.method = "GET"
        record_with_span.route = "/v1/icd10/{code}"
        record_with_span.status_code = 200
        record_with_span.duration_ms = 1.234
        line = formatter.format(record_with_span)

    assert "\n" not in line
    payload_with_span = json.loads(line)
    assert _HEX_32_RE.fullmatch(payload_with_span["trace_id"])
    assert _HEX_16_RE.fullmatch(payload_with_span["span_id"])
    assert payload_with_span["method"] == "GET"
    assert payload_with_span["route"] == "/v1/icd10/{code}"
    assert payload_with_span["status_code"] == 200
    assert payload_with_span["duration_ms"] == 1.234


def test_route_template_normalization_and_metrics_excluded(obs_db: Path) -> None:
    client = TestClient(app)

    before_200 = _metric_value(
        "medcode_http_requests_total",
        {"method": "GET", "route": "/v1/icd10/{code}", "status_code": "200"},
    )
    before_404 = _metric_value(
        "medcode_http_requests_total",
        {"method": "GET", "route": "/v1/icd10/{code}", "status_code": "404"},
    )

    assert client.get("/v1/icd10/Z20.6").status_code == 200
    assert client.get("/v1/icd10/B20").status_code == 200
    assert client.get("/v1/icd10/FAKE999").status_code == 404
    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200

    assert (
        _metric_value(
            "medcode_http_requests_total",
            {"method": "GET", "route": "/v1/icd10/{code}", "status_code": "200"},
        )
        == before_200 + 2.0
    )
    assert (
        _metric_value(
            "medcode_http_requests_total",
            {"method": "GET", "route": "/v1/icd10/{code}", "status_code": "404"},
        )
        == before_404 + 1.0
    )
    assert 'route="/v1/icd10/Z20.6"' not in metrics_resp.text
    assert 'route="/v1/icd10/B20"' not in metrics_resp.text
    assert 'route="/v1/icd10/FAKE999"' not in metrics_resp.text
    assert 'route="/metrics"' not in metrics_resp.text


def test_observability_configs_and_dashboard_valid() -> None:
    yaml_files = sorted((_REPO_ROOT / "observability").rglob("*.yml"))
    assert len(yaml_files) >= 3
    for path in yaml_files:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict), f"Invalid YAML object in {path}"

    dashboard_path = (
        _REPO_ROOT / "observability" / "grafana" / "dashboards" / "medcode-overview.json"
    )
    dashboard = json.loads(dashboard_path.read_text(encoding="utf-8"))
    assert dashboard["uid"] == "medcode-overview"
    assert len(dashboard["panels"]) >= 6
    for panel in dashboard["panels"]:
        assert panel["datasource"]["uid"] == "medcode-prometheus"
        assert panel["targets"]

    compose = yaml.safe_load((_REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "medcode-api" in services
    assert "profiles" not in services["medcode-api"]
    assert services["prometheus"]["profiles"] == ["observability"]
    assert services["grafana"]["profiles"] == ["observability"]


def test_hybrid_search_and_code_first_violation_metrics(obs_db: Path) -> None:
    conn = get_connection(obs_db)
    try:
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "G30.9",
                    "code_nodot": "G309",
                    "is_billable": 1,
                    "short_description": "Alzheimer's disease",
                    "long_description": "Alzheimer's disease, unspecified",
                    "chapter_desc": "Nervous",
                    "fetched_at": "2026-12-27T00:00:00Z",
                },
                {
                    "code": "F02.80",
                    "code_nodot": "F0280",
                    "is_billable": 1,
                    "short_description": "Dementia in other diseases",
                    "long_description": "Dementia in other diseases classified elsewhere",
                    "chapter_desc": "Mental",
                    "code_first": "Alzheimer's disease (G30.-)",
                    "fetched_at": "2026-12-27T00:00:00Z",
                },
            ],
        )
        rebuild_fy2027_fts_index(conn)
    finally:
        conn.close()

    client = TestClient(app)
    before_hybrid = _metric_value("medcode_hybrid_search_duration_seconds_count")
    before_cf = _metric_value("medcode_code_first_violations_total")

    hyb_resp = client.get("/v1/icd10/hybrid-search?q=fasciits")
    assert hyb_resp.status_code == 200
    assert _HEX_32_RE.fullmatch(hyb_resp.headers.get("x-trace-id", ""))

    cf_resp = client.post("/v1/claims/scrub", json={"icd10_codes": ["F02.80", "G30.9"]})
    assert cf_resp.status_code == 200
    assert cf_resp.json()["claim_status"] == "FAIL"

    assert _metric_value("medcode_hybrid_search_duration_seconds_count") == before_hybrid + 1.0
    assert _metric_value("medcode_code_first_violations_total") == before_cf + 1.0

    dashboard_text = (
        _REPO_ROOT / "observability" / "grafana" / "dashboards" / "medcode-overview.json"
    ).read_text(encoding="utf-8")
    assert "medcode_hybrid_search_duration_seconds_bucket" in dashboard_text
    assert "medcode_code_first_violations_total" in dashboard_text
