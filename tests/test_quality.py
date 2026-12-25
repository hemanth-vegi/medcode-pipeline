"""Offline unit tests for scraper/quality.py."""

from __future__ import annotations

import json
from pathlib import Path

from scraper.db import (
    get_connection,
    init_db,
    upsert_fy2027_changes,
    upsert_fy2027_rules,
    upsert_hcpcs_records,
    upsert_terminology_records,
)
from scraper.quality import ICD10_CODE_RE, format_health_report_summary, run_health_check


def test_run_health_check_detects_all_issue_categories_and_caps_examples(
    tmp_path: Path,
) -> None:
    conn = get_connection(tmp_path / "dirty.db")
    try:
        init_db(conn)
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "B20",
                    "code_nodot": "B20",
                    "is_billable": 1,
                    "short_description": "HIV",
                    "long_description": "Human immunodeficiency virus disease",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "E11",
                    "code_nodot": "E11",
                    "is_billable": 0,
                    "short_description": "DM2",
                    "long_description": "Type 2 diabetes mellitus",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "BAD_CODE",
                    "code_nodot": "BADCODE",
                    "is_billable": 1,
                    "short_description": "",
                    "long_description": "   ",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
            ],
        )
        upsert_fy2027_changes(
            conn,
            [
                {
                    "code": f"D99.{i}",
                    "change_type": "DELETED",
                    "description": f"Old code {i}",
                    "section_context": "[Billable]",
                    "fetched_at": "2026-12-24T00:00:00Z",
                }
                for i in range(18)
            ],
        )
        upsert_hcpcs_records(
            conn,
            [
                {"code": "A0021", "description": "Amb", "fetched_at": "2026-12-24T00:00:00Z"},
                {"code": "Z9999", "description": "   ", "fetched_at": "2026-12-24T00:00:00Z"},
            ],
        )
        upsert_terminology_records(
            conn,
            [
                {
                    "primary_name": "HIV disease",
                    "consumer_name": "HIV",
                    "icd10_codes": "B20; E11",
                    "synonyms": "",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "primary_name": "Legacy condition",
                    "consumer_name": "",
                    "icd10_codes": "; ".join(f"D99.{i}" for i in range(18)) + "; X99.9?; UNKNOWN1",
                    "synonyms": "",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
            ],
        )

        out_json = tmp_path / "health_report.json"
        report = run_health_check(conn, output_path=out_json)

        assert out_json.exists()
        saved = json.loads(out_json.read_text(encoding="utf-8"))
        assert saved["health_score"] == report["health_score"]

        fi = report["format_integrity"]
        assert fi["icd10_fy2027_rules"]["total"] == 3
        assert fi["icd10_fy2027_rules"]["valid"] == 2
        assert fi["icd10_fy2027_rules"]["invalid"] == 1
        assert fi["icd10_fy2027_rules"]["invalid_examples"] == ["BAD_CODE"]
        assert fi["hcpcs_billing"]["standard"] == 1
        assert fi["hcpcs_billing"]["non_standard"] == 1
        assert fi["hcpcs_billing"]["non_standard_examples"] == ["Z9999"]
        assert fi["medical_terminology_qmarks"]["rows_with_qmark"] == 1

        comp = report["completeness"]
        assert comp["icd10_fy2027_empty_descriptions"] == 1
        assert comp["hcpcs_empty_descriptions"] == 1
        assert comp["terminology_empty_consumer_names"] == 1

        cw = report["crosswalk_audit"]
        assert cw["total_terminology_conditions"] == 2
        assert cw["total_icd10_references"] == 22
        assert cw["active_billable_matches"] == 1
        assert cw["non_billable_header_matches"] == 1
        assert cw["deprecated_fy2027_matches"] == 18
        assert cw["unresolved_code_references"] == 2
        assert len(cw["deprecated_examples"]) == 15
        assert len(cw["unresolved_examples"]) == 2
        assert 0.0 <= report["health_score"] < 70.0
        assert report["status"] == "degraded"

        summary = format_health_report_summary(report)
        assert "Data Health Report" in summary
        assert "Deprecated FY 2027" in summary
    finally:
        conn.close()


def test_run_health_check_clean_dataset_scores_100(tmp_path: Path) -> None:
    conn = get_connection(tmp_path / "clean.db")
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
                    "fetched_at": "2026-12-24T00:00:00Z",
                }
            ],
        )
        upsert_hcpcs_records(
            conn,
            [{"code": "G0432", "description": "HIV screen", "fetched_at": "2026-12-24T00:00:00Z"}],
        )
        upsert_terminology_records(
            conn,
            [
                {
                    "primary_name": "HIV disease",
                    "consumer_name": "HIV",
                    "icd10_codes": "B20",
                    "synonyms": "AIDS",
                    "fetched_at": "2026-12-24T00:00:00Z",
                }
            ],
        )

        report = run_health_check(conn, output_path=None)
        assert report["health_score"] == 100.0
        assert report["status"] == "healthy"
    finally:
        conn.close()


def test_icd10_regex_accepts_qa_and_u_codes_and_rejects_malformed() -> None:
    valid_codes = [
        "QA0",
        "QA0.0101",
        "QA1.790",
        "QA1.792",
        "U07.1",
        "U09.9",
        "B20",
        "Z20.6",
        "M67.A02",
        "A00.0",
    ]
    invalid_codes = [
        "ZZZ9",
        "123.4",
        "QB0",
        "QA99",
        "QA0.12345",
        "BAD_CODE",
        "A1",
        "",
        "b20",
    ]

    for code in valid_codes:
        assert ICD10_CODE_RE.fullmatch(code), f"Expected valid ICD-10 code: {code}"

    for code in invalid_codes:
        assert not ICD10_CODE_RE.fullmatch(code), f"Expected invalid ICD-10 code: {code}"


def test_run_health_check_accepts_qa0_and_u07_at_100(tmp_path: Path) -> None:
    conn = get_connection(tmp_path / "modern_cdc.db")
    try:
        init_db(conn)
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "QA0.0101",
                    "code_nodot": "QA00101",
                    "is_billable": 1,
                    "short_description": "SCN2A-related neurodevelopmental disorder",
                    "long_description": "SCN2A-related neurodevelopmental disorder",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "U07.1",
                    "code_nodot": "U071",
                    "is_billable": 1,
                    "short_description": "COVID-19",
                    "long_description": "COVID-19",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
            ],
        )
        upsert_hcpcs_records(
            conn,
            [{"code": "G0432", "description": "HIV screen", "fetched_at": "2026-12-24T00:00:00Z"}],
        )
        upsert_terminology_records(
            conn,
            [
                {
                    "primary_name": "COVID-19",
                    "consumer_name": "COVID-19",
                    "icd10_codes": "U07.1",
                    "synonyms": "SARS-CoV-2",
                    "fetched_at": "2026-12-24T00:00:00Z",
                }
            ],
        )

        report = run_health_check(conn, output_path=None)
        assert report["format_integrity"]["icd10_fy2027_rules"]["invalid"] == 0
        assert report["health_score"] == 100.0
    finally:
        conn.close()
