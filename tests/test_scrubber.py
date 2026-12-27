"""Offline unit tests for scraper/scrubber.py."""

from __future__ import annotations

import csv
from pathlib import Path

from scraper.db import (
    get_connection,
    init_db,
    upsert_fy2027_changes,
    upsert_fy2027_rules,
    upsert_hcpcs_records,
)
from scraper.scrubber import (
    compute_denial_risk,
    normalize_icd10_code,
    parse_excludes1_patterns,
    parse_rule_code_patterns,
    scrub_claim,
    scrub_csv_file,
    scrub_csv_rows,
)


def _seed_scrubber_db(db_path: Path) -> Path:
    conn = get_connection(db_path)
    try:
        init_db(conn)
        ts = "2026-12-25T00:00:00Z"
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "B20",
                    "code_nodot": "B20",
                    "is_billable": 1,
                    "short_description": "HIV disease",
                    "long_description": "Human immunodeficiency virus [HIV] disease",
                    "excludes1": (
                        "asymptomatic human immunodeficiency virus [HIV] infection status (Z21) | "
                        "exposure to HIV virus (Z20.6) | "
                        "inconclusive serologic evidence of HIV (R75)"
                    ),
                    "excludes2": "carrier of infectious disease (Z22.-)",
                    "fetched_at": ts,
                },
                {
                    "code": "Z21",
                    "code_nodot": "Z21",
                    "is_billable": 1,
                    "short_description": "Asymptomatic HIV infection status",
                    "long_description": (
                        "Asymptomatic human immunodeficiency virus [HIV] infection status"
                    ),
                    "excludes1": (
                        "acquired immunodeficiency syndrome (B20) | "
                        "human immunodeficiency virus [HIV] disease (B20) | "
                        "exposure to HIV (Z20.6)"
                    ),
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "Z20",
                    "code_nodot": "Z20",
                    "is_billable": 0,
                    "short_description": "Contact w/exposure to comm dis",
                    "long_description": (
                        "Contact with and (suspected) exposure to communicable diseases"
                    ),
                    "excludes1": "carrier of infectious disease (Z22.-)",
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "Z20.6",
                    "code_nodot": "Z206",
                    "is_billable": 1,
                    "short_description": "Contact w/exposure to HIV",
                    "long_description": "Contact with and (suspected) exposure to HIV",
                    "excludes1": "HIV infection status (Z21)",
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "M72.2",
                    "code_nodot": "M722",
                    "is_billable": 0,
                    "short_description": "Plantar fascial fibromatosis",
                    "long_description": "Plantar fascial fibromatosis",
                    "excludes1": "",
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "M67.A02",
                    "code_nodot": "M67A02",
                    "is_billable": 1,
                    "short_description": "Plantar fasciitis, left foot",
                    "long_description": "Plantar fasciitis, left foot",
                    "excludes1": "Dupuytren (M72.0)",
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "E10.9",
                    "code_nodot": "E109",
                    "is_billable": 1,
                    "short_description": "Type 1 diabetes w/o complications",
                    "long_description": "Type 1 diabetes mellitus without complications",
                    "excludes1": "",
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "E11.9",
                    "code_nodot": "E119",
                    "is_billable": 1,
                    "short_description": "Type 2 diabetes w/o complications",
                    "long_description": "Type 2 diabetes mellitus without complications",
                    "excludes1": "type 1 diabetes mellitus (E10.-)",
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "C50.911",
                    "code_nodot": "C50911",
                    "is_billable": 1,
                    "short_description": "Malignant neoplasm right breast",
                    "long_description": (
                        "Malignant neoplasm of unspecified site of right female breast"
                    ),
                    "excludes1": "",
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "D49.3",
                    "code_nodot": "D493",
                    "is_billable": 1,
                    "short_description": "Neoplasm unsp behavior breast",
                    "long_description": "Neoplasm of unspecified behavior of breast",
                    "excludes1": "malignant neoplasms (C00-C96)",
                    "excludes2": "",
                    "fetched_at": ts,
                },
                {
                    "code": "QA0.0101",
                    "code_nodot": "QA00101",
                    "is_billable": 1,
                    "short_description": "SCN2A neurodevelopmental disorder",
                    "long_description": "SCN2A-related neurodevelopmental disorder",
                    "excludes1": "",
                    "excludes2": "",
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
                    "code": "D69.1",
                    "change_type": "DELETED",
                    "description": "Qualitative platelet defects",
                    "section_context": "[Billable] Ch 3",
                    "fetched_at": ts,
                },
            ],
        )
        upsert_hcpcs_records(
            conn,
            [
                {"code": "G0432", "description": "Eia hiv-1/hiv-2 screen", "fetched_at": ts},
                {"code": "K0001", "description": "Standard wheelchair", "fetched_at": ts},
            ],
        )
    finally:
        conn.close()
    return db_path


def test_normalize_and_parse_excludes1_patterns() -> None:
    assert normalize_icd10_code("z206") == "Z20.6"
    assert normalize_icd10_code(" b20 ") == "B20"
    assert normalize_icd10_code("qa00101") == "QA0.0101"

    patterns = parse_excludes1_patterns(
        "HIV [HIV] status (Z21) | diabetes (E10.-) | cancer (C00-C96) | "
        "multi (C51-C52, C60.-, C63.2) | plain text (NOS)"
    )
    raws = {p["raw"] for p in patterns}
    assert raws == {"Z21", "E10.-", "C00-C96", "C51-C52", "C60.-", "C63.2"}
    assert "HIV" not in raws
    assert "NOS" not in raws


def test_scrub_claim_b20_z21_excludes1_and_full_demo_claim(tmp_path: Path) -> None:
    conn = get_connection(_seed_scrubber_db(tmp_path / "scrub.db"))
    try:
        conflict_only = scrub_claim(conn, ["B20", "Z21"])
        assert conflict_only["claim_status"] == "FAIL"
        assert len(conflict_only["conflicts"]) == 1
        assert conflict_only["conflicts"][0]["code_a"] == "B20"
        assert conflict_only["conflicts"][0]["code_b"] == "Z21"
        assert any(i["rule"] == "EXCLUDES1_CONFLICT" for i in conflict_only["issues"])

        # Full demo claim with conflict, non-billable header, deleted FY2027, valid code + dotless.
        demo = scrub_claim(
            conn,
            ["B20", "Z21", "Z20", "M72.2", "M67.A02"],
            ["g0432", "BAD99"],
        )
        assert demo["claim_status"] == "FAIL"
        rules_by_code = {}
        for item in demo["issues"]:
            rules_by_code.setdefault(item["code"], set()).add(item["rule"])

        assert "EXCLUDES1_CONFLICT" in rules_by_code["B20 / Z21"]
        assert "NON_BILLABLE_HEADER" in rules_by_code["Z20"]
        assert "DELETED_FY2027" in rules_by_code["M72.2"]
        m72_issue = next(
            i for i in demo["issues"] if i["code"] == "M72.2" and i["rule"] == "DELETED_FY2027"
        )
        assert "Plantar fascial fibromatosis" in m72_issue["message"]
        assert "UNKNOWN_CODE" in rules_by_code["BAD99"]

        m67_entry = next(r for r in demo["icd10_results"] if r["normalized_code"] == "M67.A02")
        assert m67_entry["severity"] == "OK"
        assert m67_entry["is_billable"] is True

        g_entry = next(r for r in demo["hcpcs_results"] if r["normalized_code"] == "G0432")
        assert g_entry["severity"] == "OK"
        assert g_entry["description"] == "Eia hiv-1/hiv-2 screen"
    finally:
        conn.close()


def test_scrub_claim_wildcards_ranges_dotless_and_pass(tmp_path: Path) -> None:
    conn = get_connection(_seed_scrubber_db(tmp_path / "scrub2.db"))
    try:
        # Wildcard (E10.-) catches E10.9 paired with E11.9.
        dm_conflict = scrub_claim(conn, ["E10.9", "E11.9"])
        assert dm_conflict["claim_status"] == "FAIL"
        assert len(dm_conflict["conflicts"]) == 1

        # Range (C00-C96) catches C50.911 paired with D49.3.
        ca_conflict = scrub_claim(conn, ["C50.911", "D49.3"])
        assert ca_conflict["claim_status"] == "FAIL"
        assert len(ca_conflict["conflicts"]) == 1

        # Dotless Z206 normalizes to Z20.6 and triggers B20 exclusion.
        dotless = scrub_claim(conn, ["B20", "z206"])
        assert dotless["claim_status"] == "FAIL"
        assert dotless["icd10_codes"] == ["B20", "Z20.6"]
        assert len(dotless["conflicts"]) == 1

        # Clean valid claim passes with zero errors.
        clean = scrub_claim(conn, ["QA0.0101", "M67.A02"], ["K0001"])
        assert clean["claim_status"] == "PASS"
        assert clean["error_count"] == 0
        assert clean["conflicts"] == []

        # Duplicate identical code does not self-conflict.
        dup = scrub_claim(conn, ["B20", "B20"])
        assert dup["claim_status"] == "PASS"
        assert dup["conflicts"] == []

        # Unknown ICD-10 code is flagged.
        unknown = scrub_claim(conn, ["ZZZ.9"])
        assert unknown["claim_status"] == "FAIL"
        assert unknown["issues"][0]["rule"] == "UNKNOWN_CODE"
    finally:
        conn.close()


def test_scrub_csv_rows_and_file(tmp_path: Path) -> None:
    conn = get_connection(_seed_scrubber_db(tmp_path / "scrub_csv.db"))
    try:
        rows = scrub_csv_rows(
            conn,
            [
                {"claim_id": "1", "icd10_codes": "B20; Z21", "hcpcs_codes": "G0432"},
                {"claim_id": "2", "icd10_codes": "M67.A02, QA0.0101", "hcpcs_codes": "K0001"},
            ],
        )
        assert rows[0]["claim_status"] == "FAIL"
        assert "B20 vs Z21 (Excludes1)" in rows[0]["conflicts"]
        assert rows[1]["claim_status"] == "PASS"
        assert rows[1]["error_count"] == 0
        assert rows[1]["issue_summary"] == "OK"

        in_csv = tmp_path / "in.csv"
        out_csv = tmp_path / "out.csv"
        in_csv.write_text(
            "claim_id,icd10_codes,hcpcs_codes\nC1,Z20,\nC2,M72.2,\nC3,M67.A02,K0001\n",
            encoding="utf-8",
        )
        written = scrub_csv_file(conn, in_csv, out_csv)
        assert len(written) == 3
        with out_csv.open("r", encoding="utf-8", newline="") as fh:
            parsed = list(csv.DictReader(fh))
        assert parsed[0]["claim_status"] == "FAIL"
        assert "NON_BILLABLE_HEADER" in parsed[0]["issue_summary"]
        assert "DELETED_FY2027" in parsed[1]["issue_summary"]
        assert parsed[2]["claim_status"] == "PASS"
        assert parsed[2]["warning_count"] == "0"
        assert parsed[2]["denial_risk_score"] == "0"
        assert parsed[2]["denial_risk_level"] == "LOW"
    finally:
        conn.close()


def test_rules_engine_v2_sequencing_excludes2_duplicates_replacements_and_risk(
    tmp_path: Path,
) -> None:
    # Verify rule pattern parser handles alphanumeric O00-O9A ranges and ignores (HIV)/(NOS)/(NEC)
    pats = parse_rule_code_patterns(
        "pregnancy (O00-O9A) | clostridioides (A04.7-) | [HIV] (HIV) | (NOS) | (NEC)"
    )
    assert {p["raw"] for p in pats} == {"O00-O9A", "A04.7-"}

    db_path = _seed_scrubber_db(tmp_path / "scrub_v2.db")
    conn = get_connection(db_path)
    try:
        ts = "2026-12-27T00:00:00Z"
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "G30.9",
                    "code_nodot": "G309",
                    "is_billable": 1,
                    "short_description": "Alzheimer's disease, unspecified",
                    "long_description": "Alzheimer's disease, unspecified",
                    "fetched_at": ts,
                },
                {
                    "code": "F02.80",
                    "code_nodot": "F0280",
                    "is_billable": 1,
                    "short_description": "Dementia in other diseases",
                    "long_description": "Dementia in other diseases classified elsewhere",
                    "code_first": (
                        "the underlying physiological condition, such as: | Alzheimer's (G30.-)"
                    ),
                    "fetched_at": ts,
                },
                {
                    "code": "I32",
                    "code_nodot": "I32",
                    "is_billable": 1,
                    "short_description": "Pericarditis in diseases classified elsewhere",
                    "long_description": "Pericarditis in diseases classified elsewhere",
                    "code_first": "underlying disease",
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
                    "use_additional_code": "code to identify stage of CKD (N18.1-N18.6)",
                    "fetched_at": ts,
                },
                {
                    "code": "N18.4",
                    "code_nodot": "N184",
                    "is_billable": 1,
                    "short_description": "Chronic kidney disease, stage 4",
                    "long_description": "Chronic kidney disease, stage 4 (severe)",
                    "code_first": "any associated diabetic CKD (E11.22)",
                    "fetched_at": ts,
                },
                {
                    "code": "Z22.9",
                    "code_nodot": "Z229",
                    "is_billable": 1,
                    "short_description": "Carrier of infectious disease, unspecified",
                    "long_description": "Carrier of infectious disease, unspecified",
                    "fetched_at": ts,
                },
            ],
        )
        upsert_fy2027_changes(
            conn,
            [
                {
                    "code": "M67.A02",
                    "change_type": "ADDED",
                    "description": "Plantar fasciitis, left foot",
                    "section_context": "[Billable] Ch 13",
                    "fetched_at": ts,
                }
            ],
        )

        # 1. Code First violation when manifestation placed at index 0
        cf_fail = scrub_claim(conn, ["F02.80", "G30.9"])
        assert cf_fail["claim_status"] == "FAIL"
        assert any(i["rule"] == "CODE_FIRST_VIOLATION" for i in cf_fail["issues"])
        assert cf_fail["denial_risk_score"] == 30
        assert cf_fail["denial_risk_level"] == "MEDIUM"

        # 2. Code First valid ordered pair when etiology precedes manifestation
        cf_ok = scrub_claim(conn, ["G30.9", "F02.80"])
        assert cf_ok["claim_status"] == "PASS"
        assert cf_ok["error_count"] == 0
        assert cf_ok["denial_risk_score"] == 0
        assert cf_ok["denial_risk_level"] == "LOW"

        # 3. Prose-only code_first emits INFO note rather than false ERROR
        prose_cf = scrub_claim(conn, ["I32"])
        assert prose_cf["claim_status"] == "PASS"
        assert prose_cf["error_count"] == 0
        assert prose_cf["info_count"] == 1
        assert prose_cf["issues"][0]["rule"] == "CODE_FIRST_NOTE"
        assert prose_cf["issues"][0]["severity"] == "INFO"

        # 4. Use Additional Code warning vs satisfied pair
        uac_warn = scrub_claim(conn, ["E11.22"])
        assert uac_warn["claim_status"] == "PASS"
        assert uac_warn["warning_count"] == 1
        assert uac_warn["issues"][0]["rule"] == "USE_ADDITIONAL_CODE_MISSING"
        assert uac_warn["denial_risk_score"] == 10
        assert uac_warn["denial_risk_level"] == "LOW"

        uac_ok = scrub_claim(conn, ["E11.22", "N18.4"])
        assert uac_ok["claim_status"] == "PASS"
        assert uac_ok["warning_count"] == 0

        # 5. Excludes2 emits INFO note
        ex2 = scrub_claim(conn, ["B20", "Z22.9"])
        assert ex2["claim_status"] == "PASS"
        assert ex2["info_count"] == 1
        assert ex2["issues"][0]["rule"] == "EXCLUDES2_NOTE"

        # 6. Duplicate ICD-10 and HCPCS codes emit WARNING
        dups = scrub_claim(conn, ["M67.A02", "m67a02"], ["K0001", "k0001"])
        assert dups["claim_status"] == "PASS"
        assert dups["warning_count"] == 2
        assert [i["rule"] for i in dups["issues"]] == ["DUPLICATE_CODE", "DUPLICATE_CODE"]
        assert dups["denial_risk_score"] == 20
        assert dups["denial_risk_level"] == "MEDIUM"

        # 7. Deleted FY 2027 code M72.2 attaches suggested_replacements
        del_m72 = scrub_claim(conn, ["M72.2"])
        del_issue = next(i for i in del_m72["issues"] if i["rule"] == "DELETED_FY2027")
        assert del_issue["suggested_replacements"]
        assert del_issue["suggested_replacements"][0]["code"] == "M67.A02"
        assert del_m72["icd10_results"][0]["suggested_replacements"][0]["code"] == "M67.A02"

        # 8. Risk score capping at 100 (CRITICAL)
        capped_score, capped_level = compute_denial_risk(
            [
                {"rule": "EXCLUDES1_CONFLICT", "severity": "ERROR"},
                {"rule": "DELETED_FY2027", "severity": "ERROR"},
                {"rule": "UNKNOWN_CODE", "severity": "ERROR"},
                {"rule": "CODE_FIRST_VIOLATION", "severity": "ERROR"},
            ]
        )
        assert capped_score == 100
        assert capped_level == "CRITICAL"
    finally:
        conn.close()
