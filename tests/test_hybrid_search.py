"""Offline unit tests for scraper/hybrid_search.py and eval/benchmark.py."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from eval.benchmark import format_benchmark_report, run_evaluation_benchmark
from scraper.db import (
    get_connection,
    init_db,
    rebuild_fy2027_fts_index,
    upsert_fy2027_changes,
    upsert_fy2027_rules,
    upsert_hcpcs_records,
    upsert_terminology_records,
)
from scraper.hybrid_search import hybrid_search_icd10


def _seed_hybrid_db(db_path: Path) -> Path:
    conn = get_connection(db_path)
    try:
        init_db(conn)
        ts = "2026-12-27T00:00:00Z"
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "E11",
                    "code_nodot": "E11",
                    "is_billable": 0,
                    "short_description": "Type 2 diabetes mellitus",
                    "long_description": "Type 2 diabetes mellitus",
                    "chapter_desc": "Endocrine (E00-E89)",
                    "excludes1": "type 1 diabetes mellitus (E10.-)",
                    "fetched_at": ts,
                },
                {
                    "code": "E11.9",
                    "code_nodot": "E119",
                    "is_billable": 1,
                    "short_description": "Type 2 diabetes w/o complications",
                    "long_description": "Type 2 diabetes mellitus without complications",
                    "chapter_desc": "Endocrine (E00-E89)",
                    "excludes1": "type 1 diabetes mellitus (E10.-)",
                    "fetched_at": ts,
                },
                {
                    "code": "E11.22",
                    "code_nodot": "E1122",
                    "is_billable": 1,
                    "short_description": "Type 2 diabetes w diabetic CKD",
                    "long_description": (
                        "Type 2 diabetes mellitus with diabetic chronic kidney disease"
                    ),
                    "chapter_desc": "Endocrine (E00-E89)",
                    "use_additional_code": "stage of chronic kidney disease (N18.1-N18.6)",
                    "fetched_at": ts,
                },
                {
                    "code": "I10",
                    "code_nodot": "I10",
                    "is_billable": 1,
                    "short_description": "Essential (primary) hypertension",
                    "long_description": "Essential (primary) hypertension",
                    "chapter_desc": "Circulatory (I00-I99)",
                    "fetched_at": ts,
                },
                {
                    "code": "I21.9",
                    "code_nodot": "I219",
                    "is_billable": 1,
                    "short_description": "Acute myocardial infarction, unspecified",
                    "long_description": "Acute myocardial infarction, unspecified",
                    "chapter_desc": "Circulatory (I00-I99)",
                    "fetched_at": ts,
                },
                {
                    "code": "J18.9",
                    "code_nodot": "J189",
                    "is_billable": 1,
                    "short_description": "Pneumonia, unspecified organism",
                    "long_description": "Pneumonia, unspecified organism",
                    "chapter_desc": "Respiratory (J00-J99)",
                    "fetched_at": ts,
                },
                {
                    "code": "J45.909",
                    "code_nodot": "J45909",
                    "is_billable": 1,
                    "short_description": "Unspecified asthma, uncomplicated",
                    "long_description": "Unspecified asthma, uncomplicated",
                    "chapter_desc": "Respiratory (J00-J99)",
                    "fetched_at": ts,
                },
                {
                    "code": "N39.0",
                    "code_nodot": "N390",
                    "is_billable": 1,
                    "short_description": "Urinary tract infection, site not specified",
                    "long_description": "Urinary tract infection, site not specified",
                    "chapter_desc": "Genitourinary (N00-N99)",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A02",
                    "code_nodot": "M67A02",
                    "is_billable": 1,
                    "short_description": "Plantar fasciitis, left foot",
                    "long_description": "Plantar fasciitis, left foot",
                    "chapter_desc": "Musculoskeletal (M00-M99)",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A09",
                    "code_nodot": "M67A09",
                    "is_billable": 1,
                    "short_description": "Plantar fasciitis, unspecified foot",
                    "long_description": "Plantar fasciitis, unspecified foot",
                    "chapter_desc": "Musculoskeletal (M00-M99)",
                    "fetched_at": ts,
                },
                {
                    "code": "G30.9",
                    "code_nodot": "G309",
                    "is_billable": 1,
                    "short_description": "Alzheimer's disease, unspecified",
                    "long_description": "Alzheimer's disease, unspecified",
                    "chapter_desc": "Nervous system (G00-G99)",
                    "fetched_at": ts,
                },
                {
                    "code": "F02.80",
                    "code_nodot": "F0280",
                    "is_billable": 1,
                    "short_description": "Dementia in other diseases",
                    "long_description": "Dementia in other diseases classified elsewhere",
                    "chapter_desc": "Mental (F01-F99)",
                    "code_first": "Alzheimer's disease (G30.-)",
                    "fetched_at": ts,
                },
                {
                    "code": "B20",
                    "code_nodot": "B20",
                    "is_billable": 1,
                    "short_description": "HIV disease",
                    "long_description": "Human immunodeficiency virus [HIV] disease",
                    "excludes1": "asymptomatic HIV (Z21)",
                    "excludes2": "carrier of infectious disease (Z22.-)",
                    "fetched_at": ts,
                },
                {
                    "code": "Z21",
                    "code_nodot": "Z21",
                    "is_billable": 1,
                    "short_description": "Asymptomatic HIV",
                    "long_description": "Asymptomatic HIV infection status",
                    "excludes1": "HIV disease (B20)",
                    "fetched_at": ts,
                },
                {
                    "code": "Z22.9",
                    "code_nodot": "Z229",
                    "is_billable": 1,
                    "short_description": "Carrier of infectious disease, unsp",
                    "long_description": "Carrier of infectious disease, unspecified",
                    "fetched_at": ts,
                },
                {
                    "code": "QA0.0101",
                    "code_nodot": "QA00101",
                    "is_billable": 1,
                    "short_description": "SCN2A neurodevelopmental disorder",
                    "long_description": "SCN2A-related neurodevelopmental disorder",
                    "fetched_at": ts,
                },
            ],
        )
        upsert_terminology_records(
            conn,
            [
                {
                    "primary_name": "Type 2 diabetes",
                    "consumer_name": "Diabetes mellitus",
                    "icd10_codes": "E11",
                    "synonyms": "T2DM; adult-onset diabetes",
                    "fetched_at": ts,
                },
                {
                    "primary_name": "Hypertension",
                    "consumer_name": "High blood pressure",
                    "icd10_codes": "I10",
                    "synonyms": "HTN; HBP; essential hypertension",
                    "fetched_at": ts,
                },
                {
                    "primary_name": "Plantar fasciitis",
                    "consumer_name": "Plantar fasciitis",
                    "icd10_codes": "M67.A09",
                    "synonyms": "policeman's heel",
                    "fetched_at": ts,
                },
                {
                    "primary_name": "Urinary tract infection",
                    "consumer_name": "Urinary tract infection (UTI)",
                    "icd10_codes": "N39.0",
                    "synonyms": "UTI; bladder infection",
                    "fetched_at": ts,
                },
            ],
        )
        upsert_fy2027_changes(
            conn,
            [
                {
                    "code": "M72.2",
                    "change_type": "DELETED",
                    "description": "Plantar fascial fibromatosis",
                    "section_context": "[Billable] Ch 13",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A02",
                    "change_type": "ADDED",
                    "description": "Plantar fasciitis, left foot",
                    "section_context": "[Billable] Ch 13",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A09",
                    "change_type": "ADDED",
                    "description": "Plantar fasciitis, unspecified foot",
                    "section_context": "[Billable] Ch 13",
                    "fetched_at": ts,
                },
            ],
        )
        upsert_hcpcs_records(
            conn,
            [{"code": "K0001", "description": "Standard wheelchair", "fetched_at": ts}],
        )
        rebuild_fy2027_fts_index(conn)
    finally:
        conn.close()
    return db_path


def test_hybrid_search_three_signals_and_readonly_safety(tmp_path: Path) -> None:
    db_path = _seed_hybrid_db(tmp_path / "hybrid.db")
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        # 1. Lay-symptom knowledge-graph bridge + non-billable E11 expansion when billable_only=True
        lay_sugar = hybrid_search_icd10(conn, "high blood sugar", billable_only=True, limit=5)
        assert "type 2 diabetes mellitus" in lay_sugar["expanded_terms"]
        assert lay_sugar["items"][0]["code"].startswith("E11.")
        assert all(item["billable"] is True for item in lay_sugar["items"])
        assert "terminology_bridge" in lay_sugar["items"][0]["match_reasons"]

        # 2. Lay symptom "heel pain" bridges to FY 2027 M67.A* plantar fasciitis
        heel = hybrid_search_icd10(conn, "heel pain", billable_only=False, limit=5)
        assert "plantar fasciitis" in heel["expanded_terms"]
        assert heel["items"][0]["code"].startswith("M67.A")

        # 3. Trigram typo recovery across common clinical misspellings
        typo_cases = [
            ("diabetis", "diabetes", "E11"),
            ("fasciits", "fasciitis", "M67.A"),
            ("hipertension", "hypertension", "I10"),
            ("pnumonia", "pneumonia", "J18"),
            ("astma", "asthma", "J45"),
        ]
        for raw_typo, expected_word, expected_prefix in typo_cases:
            res = hybrid_search_icd10(conn, raw_typo, billable_only=False, limit=5)
            assert expected_word in res["corrected_terms"], (raw_typo, res["corrected_terms"])
            assert res["items"], f"Expected matches for typo {raw_typo}"
            assert res["items"][0]["code"].startswith(expected_prefix), (raw_typo, res["items"])
            assert "trigram_typo_recovery" in res["items"][0]["match_reasons"]

        # 4. Dotless exact code lookup & empty query handling
        dotless = hybrid_search_icd10(conn, "qa00101", billable_only=True, limit=5)
        assert dotless["items"][0]["code"] == "QA0.0101"

        empty = hybrid_search_icd10(conn, "   ", billable_only=False, limit=5)
        assert empty["total"] == 0
        assert empty["items"] == []
    finally:
        conn.close()


def test_evaluation_benchmark_harness_offline(tmp_path: Path) -> None:
    db_path = _seed_hybrid_db(tmp_path / "bench.db")
    golden_file = tmp_path / "mini_golden.json"
    out_json = tmp_path / "bench_report.json"

    golden_file.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "queries": [
                    {
                        "id": "Q1",
                        "category": "exact_clinical",
                        "query": "essential hypertension",
                        "expected_prefixes": ["I10"],
                    },
                    {
                        "id": "Q2",
                        "category": "lay_symptom",
                        "query": "high blood sugar",
                        "expected_prefixes": ["E11"],
                    },
                    {
                        "id": "Q3",
                        "category": "lay_symptom",
                        "query": "heel pain",
                        "expected_prefixes": ["M67.A"],
                    },
                    {
                        "id": "Q4",
                        "category": "typo_recovery",
                        "query": "diabetis",
                        "expected_prefixes": ["E11"],
                    },
                    {
                        "id": "Q5",
                        "category": "typo_recovery",
                        "query": "pnumonia",
                        "expected_prefixes": ["J18"],
                    },
                    {
                        "id": "Q6",
                        "category": "fy2027_new",
                        "query": "plantar fasciitis",
                        "expected_prefixes": ["M67.A"],
                    },
                ],
                "claims": [
                    {
                        "id": "C1",
                        "description": "Excludes1 conflict",
                        "icd10_codes": ["B20", "Z21"],
                        "hcpcs_codes": [],
                        "expected_status": "FAIL",
                        "expected_rules": ["EXCLUDES1_CONFLICT"],
                        "forbidden_rules": [],
                    },
                    {
                        "id": "C2",
                        "description": "Code First violation",
                        "icd10_codes": ["F02.80", "G30.9"],
                        "hcpcs_codes": [],
                        "expected_status": "FAIL",
                        "expected_rules": ["CODE_FIRST_VIOLATION"],
                        "forbidden_rules": [],
                    },
                    {
                        "id": "C3",
                        "description": "Code First valid ordered pair",
                        "icd10_codes": ["G30.9", "F02.80"],
                        "hcpcs_codes": [],
                        "expected_status": "PASS",
                        "expected_rules": [],
                        "forbidden_rules": ["CODE_FIRST_VIOLATION"],
                    },
                    {
                        "id": "C4",
                        "description": "Excludes2 note",
                        "icd10_codes": ["B20", "Z22.9"],
                        "hcpcs_codes": [],
                        "expected_status": "PASS",
                        "expected_rules": ["EXCLUDES2_NOTE"],
                        "forbidden_rules": ["EXCLUDES1_CONFLICT"],
                    },
                    {
                        "id": "C5",
                        "description": "Deleted M72.2 replacement",
                        "icd10_codes": ["M72.2"],
                        "hcpcs_codes": [],
                        "expected_status": "FAIL",
                        "expected_rules": ["DELETED_FY2027"],
                        "expected_replacement_prefix": "M67.A",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        report = run_evaluation_benchmark(
            conn,
            golden_path=golden_file,
            output_json_path=out_json,
            enforce_assertions=True,
        )
        assert out_json.exists()
        assert report["overall"]["hybrid"]["recall_at_5"] == 1.0
        assert report["overall"]["hybrid"]["recall_at_5"] > report["overall"]["fts5"]["recall_at_5"]
        assert report["claims_benchmark"]["accuracy"] == 1.0
        table_str = format_benchmark_report(report)
        assert "Hybrid RRF" in table_str
        assert "Baseline FTS5" in table_str
        assert "100.0%" in table_str
    finally:
        conn.close()
