"""Offline unit tests for scraper/replacements.py."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from scraper.db import (
    get_connection,
    init_db,
    rebuild_fy2027_fts_index,
    upsert_fy2027_changes,
    upsert_fy2027_rules,
)
from scraper.replacements import (
    normalize_clinical_tokens,
    normalize_stem,
    suggest_replacements,
)


def _seed_replacements_db(db_path: Path) -> Path:
    conn = get_connection(db_path)
    try:
        init_db(conn)
        ts = "2026-12-27T00:00:00Z"
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "M72.2",
                    "code_nodot": "M722",
                    "is_billable": 0,
                    "short_description": "Plantar fascial fibromatosis",
                    "long_description": "Plantar fascial fibromatosis",
                    "chapter_desc": "Musculoskeletal (M00-M99)",
                    "inclusion_terms": "Ledderhose disease",
                    "fetched_at": ts,
                },
                {
                    "code": "M72.20",
                    "code_nodot": "M7220",
                    "is_billable": 1,
                    "short_description": "Plantar fascial fibromatosis, unsp foot",
                    "long_description": "Plantar fascial fibromatosis, unspecified foot",
                    "chapter_desc": "Musculoskeletal (M00-M99)",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A",
                    "code_nodot": "M67A",
                    "is_billable": 0,
                    "short_description": "Plantar fasciitis",
                    "long_description": "Plantar fasciitis",
                    "chapter_desc": "Musculoskeletal (M00-M99)",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A01",
                    "code_nodot": "M67A01",
                    "is_billable": 1,
                    "short_description": "Plantar fasciitis, right foot",
                    "long_description": "Plantar fasciitis, right foot",
                    "chapter_desc": "Musculoskeletal (M00-M99)",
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
                    "inclusion_terms": "Plantar fasciitis NOS",
                    "fetched_at": ts,
                },
                {
                    "code": "I42.0",
                    "code_nodot": "I420",
                    "is_billable": 0,
                    "short_description": "Dilated cardiomyopathy",
                    "long_description": "Dilated cardiomyopathy",
                    "chapter_desc": "Circulatory (I00-I99)",
                    "fetched_at": ts,
                },
                {
                    "code": "I42.00",
                    "code_nodot": "I4200",
                    "is_billable": 1,
                    "short_description": "Dilated cardiomyopathy, unspecified",
                    "long_description": "Dilated cardiomyopathy, unspecified",
                    "chapter_desc": "Circulatory (I00-I99)",
                    "fetched_at": ts,
                },
                {
                    "code": "I42.01",
                    "code_nodot": "I4201",
                    "is_billable": 1,
                    "short_description": "Familial-genetic dilated cardiomyopathy",
                    "long_description": "Familial-genetic dilated cardiomyopathy",
                    "chapter_desc": "Circulatory (I00-I99)",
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
                    "code": "M72.20",
                    "change_type": "ADDED",
                    "description": "Plantar fascial fibromatosis, unspecified foot",
                    "section_context": "[Billable] Ch 13",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A",
                    "change_type": "ADDED",
                    "description": "Plantar fasciitis",
                    "section_context": "[Header] Ch 13",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A01",
                    "change_type": "ADDED",
                    "description": "Plantar fasciitis, right foot",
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
                {
                    "code": "I42.0",
                    "change_type": "DELETED",
                    "description": "Dilated cardiomyopathy",
                    "section_context": "[Billable] Ch 9",
                    "fetched_at": ts,
                },
                {
                    "code": "I42.00",
                    "change_type": "ADDED",
                    "description": "Dilated cardiomyopathy, unspecified",
                    "section_context": "[Billable] Ch 9",
                    "fetched_at": ts,
                },
                {
                    "code": "I42.01",
                    "change_type": "ADDED",
                    "description": "Familial-genetic dilated cardiomyopathy",
                    "section_context": "[Billable] Ch 9",
                    "fetched_at": ts,
                },
            ],
        )
        rebuild_fy2027_fts_index(conn)
    finally:
        conn.close()
    return db_path


def test_clinical_stem_normalization_pairs_and_plurals() -> None:
    assert normalize_stem("fascial") == normalize_stem("fasciitis")
    assert normalize_stem("fibromatosis") == normalize_stem("fasciitis")
    assert normalize_stem("diabetic") == normalize_stem("diabetes")
    assert normalize_stem("renal") == normalize_stem("kidney")
    assert normalize_stem("cardiomyopathies") == "cardiomyopathy"
    assert normalize_stem("defects") == "defect"

    core = normalize_clinical_tokens(
        "Plantar fascial fibromatosis, right foot",
        drop_qualifiers=True,
    )
    assert core == ["plantar", "fasciitis"]


def test_suggest_replacements_m72_2_top3_and_readonly_safety(tmp_path: Path) -> None:
    db_path = _seed_replacements_db(tmp_path / "repl.db")
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        m72_suggestions = suggest_replacements(conn, "M72.2", limit=5)
        assert len(m72_suggestions) >= 3
        top3_codes = {item["code"] for item in m72_suggestions[:3]}
        assert top3_codes == {"M67.A01", "M67.A02", "M67.A09"}

        # Non-billable header M67.A and deleted code M72.2 itself are never suggested.
        all_codes = {item["code"] for item in m72_suggestions}
        assert "M67.A" not in all_codes
        assert "M72.2" not in all_codes

        for item in m72_suggestions:
            assert 0.0 <= item["confidence"] <= 1.0
            assert item["reason"] == "fy2027_added_replacement"
            assert item["description"]

        # Prefix expansion deleted code I42.0 resolves to I42.00 and I42.01.
        i42_suggestions = suggest_replacements(conn, "i420", limit=5)
        assert {item["code"] for item in i42_suggestions[:2]} == {"I42.00", "I42.01"}

        # Edge cases
        assert suggest_replacements(conn, "", limit=5) == []
        assert suggest_replacements(conn, "M72.2", limit=0) == []
    finally:
        conn.close()
