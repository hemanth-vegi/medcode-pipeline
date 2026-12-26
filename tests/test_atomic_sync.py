"""Offline unit tests for scraper/atomic_sync.py, CLI flags, telemetry, and scheduled workflow."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import main as cli_main
from api.app import app
from api.observability import REGISTRY, refresh_dataset_gauges
from scraper.atomic_sync import rollback_database, run_atomic_sync
from scraper.db import (
    get_connection,
    init_db,
    rebuild_fy2027_fts_index,
    search_icd10_fts,
    upsert_fy2027_rules,
    upsert_hcpcs_records,
    upsert_terminology_records,
)
from scraper.quality import run_health_check

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TS = "2026-12-27T00:00:00Z"


def _seed_clean_db(
    conn: sqlite3.Connection,
    extra_rules: int = 0,
    invalid_rule: bool = False,
) -> None:
    rules = [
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
            "fetched_at": _TS,
        },
        {
            "code": "Z21",
            "code_nodot": "Z21",
            "is_billable": 1,
            "short_description": "Asymptomatic HIV",
            "long_description": "Asymptomatic human immunodeficiency virus [HIV] infection status",
            "chapter_desc": "Factors",
            "includes": "",
            "inclusion_terms": "",
            "excludes1": "HIV disease (B20)",
            "excludes2": "",
            "code_first": "",
            "use_additional_code": "",
            "fetched_at": _TS,
        },
    ]
    for i in range(extra_rules):
        code = f"E11.{i:02d}"
        rules.append(
            {
                "code": code,
                "code_nodot": code.replace(".", ""),
                "is_billable": 1,
                "short_description": f"Diabetes {i}",
                "long_description": f"Type 2 diabetes mellitus variant {i}",
                "chapter_desc": "Endocrine",
                "includes": "",
                "inclusion_terms": "",
                "excludes1": "",
                "excludes2": "",
                "code_first": "",
                "use_additional_code": "",
                "fetched_at": _TS,
            }
        )
    if invalid_rule:
        rules.append(
            {
                "code": "BAD_CODE",
                "code_nodot": "BADCODE",
                "is_billable": 1,
                "short_description": "Broken",
                "long_description": "Invalid test code",
                "chapter_desc": "Test",
                "includes": "",
                "inclusion_terms": "",
                "excludes1": "",
                "excludes2": "",
                "code_first": "",
                "use_additional_code": "",
                "fetched_at": _TS,
            }
        )

    upsert_fy2027_rules(conn, rules)
    upsert_hcpcs_records(
        conn,
        [
            {
                "code": "G0432",
                "description": "Eia hiv-1/hiv-2 screen",
                "fetched_at": _TS,
            }
        ],
    )
    upsert_terminology_records(
        conn,
        [
            {
                "primary_name": "HIV disease",
                "consumer_name": "HIV",
                "icd10_codes": "B20",
                "synonyms": "AIDS",
                "fetched_at": _TS,
            }
        ],
    )


def _create_live_db(db_path: Path, extra_rules: int = 0) -> None:
    conn = get_connection(db_path)
    try:
        init_db(conn)
        _seed_clean_db(conn, extra_rules=extra_rules)
        rebuild_fy2027_fts_index(conn)
        run_health_check(conn, output_path=db_path.parent / "health_report.json")
    finally:
        conn.close()


def _metric_value(name: str, labels: dict[str, str] | None = None) -> float:
    value = REGISTRY.get_sample_value(name, labels or {})
    return float(value) if value is not None else 0.0


def test_atomic_sync_happy_path_creates_backup_swaps_and_exports(tmp_path: Path) -> None:
    db_path = tmp_path / "medical_coding.db"
    out_dir = tmp_path / "exports"
    _create_live_db(db_path, extra_rules=0)

    # Plant a stale staging file to confirm cleanup.
    staging_path = db_path.with_name(f"{db_path.name}.staging")
    staging_path.write_bytes(b"stale leftover bytes")

    def runner(conn: sqlite3.Connection) -> None:
        _seed_clean_db(conn, extra_rules=3)

    result = run_atomic_sync(
        db_path=db_path,
        output_dir=out_dir,
        min_health_score=100.0,
        max_row_drop_pct=5.0,
        sync_runner=runner,
    )

    assert result["status"] == "success"
    assert result["reason"] is None
    assert result["health_score"] == 100.0
    assert result["duration_seconds"] >= 0.0
    assert result["rollback_available"] is True
    assert result["rolled_back"] is False
    assert result["table_counts"]["icd10_fy2027_rules"] == 5
    assert result["row_deltas"]["icd10_fy2027_rules"] == 3
    assert result["row_deltas"]["hcpcs_billing"] == 0

    # No leftover staging or WAL/SHM sidecars.
    assert not staging_path.exists()
    assert not Path(f"{staging_path}-wal").exists()
    assert not Path(f"{staging_path}-shm").exists()
    assert not (tmp_path / "health_report.json.staging").exists()

    # Backup preserves previous live DB (2 rules).
    backup_path = db_path.with_name(f"{db_path.name}.bak")
    assert backup_path.exists()
    bak_conn = sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True)
    try:
        assert bak_conn.execute("SELECT COUNT(*) FROM icd10_fy2027_rules").fetchone()[0] == 2
    finally:
        bak_conn.close()

    # Live DB updated and FTS5 index rebuilt.
    live_conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    live_conn.row_factory = sqlite3.Row
    try:
        assert live_conn.execute("SELECT COUNT(*) FROM icd10_fy2027_rules").fetchone()[0] == 5
        total, rows = search_icd10_fts(live_conn, "diabetes")
        assert total == 3
        assert len(rows) == 3
    finally:
        live_conn.close()

    # Metadata persisted in both db parent and distinct output_dir.
    meta_file = tmp_path / "sync_metadata.json"
    out_meta_file = out_dir / "sync_metadata.json"
    assert meta_file.exists()
    assert out_meta_file.exists()
    saved = json.loads(meta_file.read_text(encoding="utf-8"))
    assert saved["status"] == "success"
    assert saved["row_deltas"]["icd10_fy2027_rules"] == 3

    # CSVs exported from newly swapped live DB.
    assert (out_dir / "fy2027_icd10_full_rules.csv").exists()
    assert (out_dir / "hcpcs_billing.csv").exists()
    assert (out_dir / "medical_terminology.csv").exists()


def test_atomic_sync_aborts_on_low_health_score(tmp_path: Path) -> None:
    db_path = tmp_path / "medical_coding.db"
    _create_live_db(db_path, extra_rules=0)
    live_report_path = tmp_path / "health_report.json"
    original_report_text = live_report_path.read_text(encoding="utf-8")

    def bad_runner(conn: sqlite3.Connection) -> None:
        _seed_clean_db(conn, extra_rules=1, invalid_rule=True)

    result = run_atomic_sync(
        db_path=db_path,
        output_dir=tmp_path,
        min_health_score=100.0,
        max_row_drop_pct=5.0,
        sync_runner=bad_runner,
    )

    assert result["status"] == "aborted"
    assert result["health_score"] < 100.0
    assert "below minimum" in result["reason"]
    assert not db_path.with_name(f"{db_path.name}.staging").exists()
    assert live_report_path.read_text(encoding="utf-8") == original_report_text

    # Live DB remains untouched with original 2 rules.
    live_conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        assert live_conn.execute("SELECT COUNT(*) FROM icd10_fy2027_rules").fetchone()[0] == 2
        bad_cnt = live_conn.execute(
            "SELECT COUNT(*) FROM icd10_fy2027_rules WHERE code = 'BAD_CODE'"
        ).fetchone()[0]
        assert bad_cnt == 0
    finally:
        live_conn.close()

    saved = json.loads((tmp_path / "sync_metadata.json").read_text(encoding="utf-8"))
    assert saved["status"] == "aborted"
    assert saved["rolled_back"] is False


def test_atomic_sync_aborts_on_row_drop_exceeding_threshold(tmp_path: Path) -> None:
    db_path = tmp_path / "medical_coding.db"
    # Baseline has 2 + 18 = 20 rules.
    _create_live_db(db_path, extra_rules=18)

    def shrinking_runner(conn: sqlite3.Connection) -> None:
        # Clean 100.0 health score, but drops 18/20 rules (90% drop > 5% limit).
        _seed_clean_db(conn, extra_rules=0)

    result = run_atomic_sync(
        db_path=db_path,
        output_dir=tmp_path,
        min_health_score=100.0,
        max_row_drop_pct=5.0,
        sync_runner=shrinking_runner,
    )

    assert result["status"] == "aborted"
    assert result["health_score"] == 100.0
    assert "dropped" in result["reason"]
    assert "icd10_fy2027_rules" in result["reason"]
    assert result["row_deltas"]["icd10_fy2027_rules"] == -18
    assert not db_path.with_name(f"{db_path.name}.staging").exists()

    live_conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        assert live_conn.execute("SELECT COUNT(*) FROM icd10_fy2027_rules").fetchone()[0] == 20
    finally:
        live_conn.close()


def test_rollback_database_restores_backup_and_preserves_bak(tmp_path: Path) -> None:
    db_path = tmp_path / "medical_coding.db"
    _create_live_db(db_path, extra_rules=0)

    def upgrade_runner(conn: sqlite3.Connection) -> None:
        _seed_clean_db(conn, extra_rules=4)

    sync_res = run_atomic_sync(
        db_path=db_path,
        output_dir=tmp_path,
        sync_runner=upgrade_runner,
    )
    assert sync_res["status"] == "success"
    assert sync_res["table_counts"]["icd10_fy2027_rules"] == 6

    rb_res = rollback_database(db_path=db_path, output_dir=tmp_path)
    assert rb_res["status"] == "rolled_back"
    assert rb_res["rolled_back"] is True
    assert rb_res["rollback_available"] is True
    assert rb_res["health_score"] == 100.0
    assert rb_res["table_counts"]["icd10_fy2027_rules"] == 2
    assert rb_res["row_deltas"]["icd10_fy2027_rules"] == -4

    # Backup file is preserved after rollback.
    assert db_path.with_name(f"{db_path.name}.bak").exists()

    # Restored live DB has original 2 rules.
    live_conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        assert live_conn.execute("SELECT COUNT(*) FROM icd10_fy2027_rules").fetchone()[0] == 2
    finally:
        live_conn.close()

    # Missing backup raises FileNotFoundError.
    with pytest.raises(FileNotFoundError):
        rollback_database(db_path=tmp_path / "no_such.db")


def test_cli_atomic_sync_and_rollback_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "medical_coding.db"
    _create_live_db(db_path, extra_rules=0)

    # Missing backup exits 1.
    assert (
        cli_main.main(["--rollback-db", "--db-path", str(db_path), "--output-dir", str(tmp_path)])
        == 1
    )

    # Mock default_sync_runner so CLI --atomic-sync runs offline.
    monkeypatch.setattr(
        "scraper.atomic_sync.default_sync_runner",
        lambda conn, force_download=False: _seed_clean_db(conn, extra_rules=2),
    )
    assert (
        cli_main.main(["--atomic-sync", "--db-path", str(db_path), "--output-dir", str(tmp_path)])
        == 0
    )

    # Aborted CLI run exits 1.
    monkeypatch.setattr(
        "scraper.atomic_sync.default_sync_runner",
        lambda conn, force_download=False: _seed_clean_db(conn, invalid_rule=True),
    )
    assert (
        cli_main.main(["--atomic-sync", "--db-path", str(db_path), "--output-dir", str(tmp_path)])
        == 1
    )

    # Rollback now succeeds and exits 0.
    assert (
        cli_main.main(["--rollback-db", "--db-path", str(db_path), "--output-dir", str(tmp_path)])
        == 0
    )


def test_prometheus_exposes_etl_sync_metrics_and_handles_missing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "medical_coding.db"
    _create_live_db(db_path, extra_rules=0)
    meta_path = tmp_path / "sync_metadata.json"
    monkeypatch.setenv("MEDCODE_DB_PATH", str(db_path))

    client = TestClient(app)

    # Missing sync_metadata.json does not crash /metrics and sets gauges to 0.
    resp_missing = client.get("/metrics")
    assert resp_missing.status_code == 200
    assert "medcode_etl_last_sync_timestamp_seconds" in resp_missing.text
    assert "medcode_etl_last_sync_duration_seconds" in resp_missing.text
    assert "medcode_etl_last_sync_success" in resp_missing.text
    assert "medcode_etl_last_sync_row_delta" in resp_missing.text
    assert _metric_value("medcode_etl_last_sync_success") == 0.0
    assert _metric_value("medcode_etl_last_sync_duration_seconds") == 0.0
    assert _metric_value("medcode_etl_last_sync_timestamp_seconds") == 0.0

    # Success metadata sets success=1.0, duration, timestamp, and row deltas.
    meta_path.write_text(
        json.dumps(
            {
                "status": "success",
                "finished_at": "2026-12-27T06:00:12Z",
                "duration_seconds": 12.34,
                "row_deltas": {
                    "icd10_fy2027_rules": 15,
                    "hcpcs_billing": -2,
                },
            }
        ),
        encoding="utf-8",
    )
    resp_ok = client.get("/metrics")
    assert resp_ok.status_code == 200
    assert _metric_value("medcode_etl_last_sync_success") == 1.0
    assert _metric_value("medcode_etl_last_sync_duration_seconds") == pytest.approx(12.34)
    assert _metric_value("medcode_etl_last_sync_timestamp_seconds") > 0.0
    assert _metric_value("medcode_etl_last_sync_row_delta", {"table": "icd10_fy2027_rules"}) == 15.0
    assert _metric_value("medcode_etl_last_sync_row_delta", {"table": "hcpcs_billing"}) == -2.0

    # Aborted metadata sets success=0.0.
    meta_path.write_text(
        json.dumps(
            {
                "status": "aborted",
                "finished_at": "2026-12-27T07:00:00Z",
                "duration_seconds": 4.5,
                "row_deltas": {"icd10_fy2027_rules": -50},
            }
        ),
        encoding="utf-8",
    )
    refresh_dataset_gauges(db_path)
    assert _metric_value("medcode_etl_last_sync_success") == 0.0
    assert _metric_value("medcode_etl_last_sync_duration_seconds") == pytest.approx(4.5)
    assert (
        _metric_value("medcode_etl_last_sync_row_delta", {"table": "icd10_fy2027_rules"}) == -50.0
    )


def test_scheduled_workflow_and_grafana_panel_valid() -> None:
    workflow_path = _REPO_ROOT / ".github" / "workflows" / "scheduled-etl.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    # PyYAML parses bare `on:` as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    assert triggers["schedule"][0]["cron"] == "0 6 * * 1"
    assert "force_download" in triggers["workflow_dispatch"]["inputs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "scheduled-atomic-etl" in workflow["jobs"]

    dashboard_path = (
        _REPO_ROOT / "observability" / "grafana" / "dashboards" / "medcode-overview.json"
    )
    dashboard = json.loads(dashboard_path.read_text(encoding="utf-8"))
    assert len(dashboard["panels"]) == 8
    panel_8 = dashboard["panels"][7]
    assert panel_8["id"] == 8
    assert panel_8["title"] == "ETL Last Sync Status & Duration"
    assert panel_8["datasource"]["uid"] == "medcode-prometheus"
    exprs = [t["expr"] for t in panel_8["targets"]]
    assert "medcode_etl_last_sync_success" in exprs
    assert "medcode_etl_last_sync_duration_seconds" in exprs
