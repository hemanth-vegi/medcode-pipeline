"""Unit tests for the FastAPI validation, FTS5 search, and FY 2027 API."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.app import app
from scraper.db import (
    get_connection,
    init_db,
    rebuild_fy2027_fts_index,
    upsert_fy2027_changes,
    upsert_fy2027_rules,
    upsert_hcpcs_records,
    upsert_icd10_records,
    upsert_terminology_records,
)


@pytest.fixture()
def seeded_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "test_api.db"
    conn = get_connection(db_path)
    try:
        init_db(conn)
        upsert_icd10_records(
            conn,
            [
                {
                    "code": "B20",
                    "description": "Human immunodeficiency virus [HIV] disease",
                    "category_prefix": "B20",
                    "fetched_at": "2026-12-24T00:00:00Z",
                }
            ],
        )
        upsert_terminology_records(
            conn,
            [
                {
                    "primary_name": "HIV positive",
                    "consumer_name": "HIV positive",
                    "icd10_codes": "Z21",
                    "synonyms": "HIV+; HTLV3-pos",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "primary_name": "AIDS",
                    "consumer_name": "AIDS",
                    "icd10_codes": "B20",
                    "synonyms": "HIV / AIDS; auto immune deficiency syndrome",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
            ],
        )
        upsert_fy2027_rules(
            conn,
            [
                {
                    "code": "B20",
                    "code_nodot": "B20",
                    "is_billable": 1,
                    "short_description": "HIV disease",
                    "long_description": "Human immunodeficiency virus [HIV] disease",
                    "chapter_desc": "Certain infectious and parasitic diseases (A00-B99)",
                    "includes": "acquired immune deficiency syndrome [AIDS]",
                    "inclusion_terms": "",
                    "excludes1": "asymptomatic HIV infection status (Z21)",
                    "excludes2": "carrier of infectious disease (Z22.-)",
                    "code_first": "O98.7-",
                    "use_additional_code": "code(s) to identify all manifestations",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "Z20",
                    "code_nodot": "Z20",
                    "is_billable": 0,
                    "short_description": "Contact w and exposure to comm dis",
                    "long_description": (
                        "Contact with and (suspected) exposure to communicable diseases"
                    ),
                    "chapter_desc": "Factors influencing health status (Z00-Z99)",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "carrier of infectious disease (Z22.-)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "Z20.6",
                    "code_nodot": "Z206",
                    "is_billable": 1,
                    "short_description": "Contact w and exposure to HIV",
                    "long_description": (
                        "Contact with and (suspected) exposure to human "
                        "immunodeficiency virus [HIV]"
                    ),
                    "chapter_desc": "Factors influencing health status (Z00-Z99)",
                    "includes": "",
                    "inclusion_terms": "HIV exposure NOS",
                    "excludes1": "HIV infection status (Z21)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "Z21",
                    "code_nodot": "Z21",
                    "is_billable": 1,
                    "short_description": "Asymptomatic HIV infection status",
                    "long_description": (
                        "Asymptomatic human immunodeficiency virus [HIV] infection status"
                    ),
                    "chapter_desc": "Factors influencing health status (Z00-Z99)",
                    "includes": "",
                    "inclusion_terms": "HIV positive NOS",
                    "excludes1": "HIV disease (B20)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "M67.A",
                    "code_nodot": "M67A",
                    "is_billable": 0,
                    "short_description": "Plantar fasciitis",
                    "long_description": "Plantar fasciitis",
                    "chapter_desc": "Diseases of the musculoskeletal system (M00-M99)",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "Dupuytren (M72.0)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "M67.A02",
                    "code_nodot": "M67A02",
                    "is_billable": 1,
                    "short_description": "Plantar fasciitis, left foot",
                    "long_description": "Plantar fasciitis, left foot",
                    "chapter_desc": "Diseases of the musculoskeletal system (M00-M99)",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "Dupuytren (M72.0)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "M72.2",
                    "code_nodot": "M722",
                    "is_billable": 0,
                    "short_description": "Plantar fascial fibromatosis",
                    "long_description": "Plantar fascial fibromatosis",
                    "chapter_desc": "Diseases of the musculoskeletal system (M00-M99)",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
            ],
        )
        upsert_hcpcs_records(
            conn,
            [
                {
                    "code": "G0432",
                    "description": "Eia hiv-1/hiv-2 screen",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "K0001",
                    "description": "Standard wheelchair",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "E2210",
                    "description": "Wheelchair bearings",
                    "fetched_at": "2026-12-24T00:00:00Z",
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
                    "section_context": (
                        "[Billable] Ch 13: Disorders of synovium and tendon (M65-M67)"
                    ),
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "M72.2",
                    "change_type": "DELETED",
                    "description": "Plantar fascial fibromatosis",
                    "section_context": "[Billable] Ch 13",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "D69.1",
                    "change_type": "DELETED",
                    "description": "Qualitative platelet defects",
                    "section_context": "[Billable] Ch 3",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "L02.232",
                    "change_type": "REVISED",
                    "description": "Carbuncle of back [any part, except buttock and flank]",
                    "section_context": "[Billable] Ch 12",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
            ],
        )
        rebuild_fy2027_fts_index(conn)
    finally:
        conn.close()

    monkeypatch.setenv("MEDCODE_DB_PATH", str(db_path))
    return db_path


def test_health_ok_and_degraded(
    seeded_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["db_exists"] is True
    assert body["table_counts"]["icd10_fy2027_rules"] == 7
    assert body["table_counts"]["icd10_fy2027_changes"] == 4

    missing_path = tmp_path / "does_not_exist.db"
    monkeypatch.setenv("MEDCODE_DB_PATH", str(missing_path))
    degraded = client.get("/health")
    assert degraded.status_code == 200
    assert degraded.json()["status"] == "degraded"
    assert degraded.json()["db_exists"] is False
    assert client.get("/v1/icd10/B20").status_code == 503


def test_get_icd10_code_billable_header_dotless_and_404(seeded_db: Path) -> None:
    client = TestClient(app)

    b20 = client.get("/v1/icd10/B20")
    assert b20.status_code == 200
    assert b20.json()["is_billable"] is True
    assert b20.json()["valid"] is True
    assert "Z21" in b20.json()["excludes1"]

    z20 = client.get("/v1/icd10/Z20")
    assert z20.status_code == 200
    assert z20.json()["is_billable"] is False

    z206 = client.get("/v1/icd10/z206")
    assert z206.status_code == 200
    assert z206.json()["code"] == "Z20.6"
    assert z206.json()["is_billable"] is True

    m67 = client.get("/v1/icd10/M67.A02")
    assert m67.status_code == 200
    assert m67.json()["fy2027_changes"][0]["change_type"] == "ADDED"

    missing = client.get("/v1/icd10/FAKE1")
    assert missing.status_code == 404
    assert missing.json()["detail"]["error"] == "code_not_found"


def test_validate_batch_and_size_limit(seeded_db: Path) -> None:
    client = TestClient(app)
    resp = client.post(
        "/v1/icd10/validate-batch",
        json={"codes": ["B20", "Z20", "Z206", "M67.A02", "FAKE1"]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 5
    assert body["valid_count"] == 4
    assert body["billable_count"] == 3

    by_input = {item["input_code"]: item for item in body["results"]}
    assert by_input["Z20"]["valid"] is True
    assert by_input["Z20"]["is_billable"] is False
    assert "header" in by_input["Z20"]["warning"].lower()
    assert by_input["Z206"]["normalized_code"] == "Z20.6"
    assert by_input["Z206"]["is_billable"] is True
    assert by_input["FAKE1"]["valid"] is False

    too_many = client.post("/v1/icd10/validate-batch", json={"codes": ["B20"] * 501})
    assert too_many.status_code == 422


def test_search_icd10_fts_billable_and_punctuation_safety(seeded_db: Path) -> None:
    client = TestClient(app)

    all_pf = client.get("/v1/icd10/search?q=plantar+fasciitis&billable_only=false")
    assert all_pf.status_code == 200
    assert all_pf.json()["total"] == 2
    assert {r["code"] for r in all_pf.json()["results"]} == {"M67.A", "M67.A02"}

    billable_pf = client.get("/v1/icd10/search?q=plantar+fasciitis&billable_only=true")
    assert billable_pf.status_code == 200
    assert billable_pf.json()["total"] == 1
    assert billable_pf.json()["results"][0]["code"] == "M67.A02"

    punct = client.get("/v1/icd10/search?q=HIV/AIDS+(test)")
    assert punct.status_code == 200


def test_fy2027_changes_and_terminology_search(seeded_db: Path) -> None:
    client = TestClient(app)

    added = client.get("/v1/fy2027/changes?change_type=added&prefix=M67")
    assert added.status_code == 200
    assert added.json()["total"] == 1
    assert added.json()["results"][0]["code"] == "M67.A02"

    invalid = client.get("/v1/fy2027/changes?change_type=BOGUS")
    assert invalid.status_code == 422

    term = client.get("/v1/terminology/search?q=HIV")
    assert term.status_code == 200
    assert term.json()["total"] == 2
    by_name = {r["primary_name"]: r for r in term.json()["results"]}
    assert by_name["HIV positive"]["mapped_icd10_codes"][0]["code"] == "Z21"
    assert by_name["HIV positive"]["mapped_icd10_codes"][0]["is_billable"] is True
    assert by_name["AIDS"]["mapped_icd10_codes"][0]["code"] == "B20"


def test_health_quality_endpoint(seeded_db: Path) -> None:
    client = TestClient(app)
    resp = client.get("/v1/health/quality")
    assert resp.status_code == 200
    body = resp.json()
    assert 0.0 <= body["health_score"] <= 100.0
    assert "format_integrity" in body
    assert "completeness" in body
    assert "crosswalk_audit" in body
    assert body["crosswalk_audit"]["total_terminology_conditions"] == 2


def test_dashboard_root_serves_html(seeded_db: Path) -> None:
    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert "Claim Scrubber" in resp.text
    assert "Code Search" in resp.text
    assert "CSV Upload &amp; Data Health" in resp.text


def test_hcpcs_lookup_and_search(seeded_db: Path) -> None:
    client = TestClient(app)

    single = client.get("/v1/hcpcs/k0001")
    assert single.status_code == 200
    assert single.json()["code"] == "K0001"
    assert single.json()["description"] == "Standard wheelchair"

    missing = client.get("/v1/hcpcs/Z9999")
    assert missing.status_code == 404

    search = client.get("/v1/hcpcs/search?q=wheelchair")
    assert search.status_code == 200
    assert search.json()["total"] == 2
    assert {r["code"] for r in search.json()["results"]} == {"K0001", "E2210"}


def test_claims_scrub_and_csv_upload(seeded_db: Path) -> None:
    client = TestClient(app)

    empty = client.post("/v1/claims/scrub", json={"icd10_codes": [], "hcpcs_codes": []})
    assert empty.status_code == 422

    resp = client.post(
        "/v1/claims/scrub",
        json={
            "icd10_codes": ["B20", "Z21", "Z20", "M72.2", "M67.A02"],
            "hcpcs_codes": ["G0432", "K0001"],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["claim_status"] == "FAIL"
    assert any(c["code_a"] == "B20" and c["code_b"] == "Z21" for c in body["conflicts"])
    issue_rules = {i["rule"] for i in body["issues"]}
    assert {"EXCLUDES1_CONFLICT", "NON_BILLABLE_HEADER", "DELETED_FY2027"}.issubset(issue_rules)

    # CSV upload endpoint
    csv_payload = b"claim_id,icd10_codes,hcpcs_codes\nC1,B20; Z21,G0432\nC2,M67.A02,K0001\n"
    up = client.post(
        "/v1/claims/scrub-csv",
        files={"file": ("demo.csv", csv_payload, "text/csv")},
    )
    assert up.status_code == 200
    assert "text/csv" in up.headers["content-type"]
    assert 'filename="scrubbed_demo.csv"' in up.headers.get("content-disposition", "")
    text = up.text
    assert "claim_status,error_count,issue_summary,conflicts" in text
    assert "B20 vs Z21 (Excludes1)" in text
    assert "PASS,0,OK," in text

    bad = client.post(
        "/v1/claims/scrub-csv",
        files={"file": ("bad.csv", b"wrong_col,other\n1,2\n", "text/csv")},
    )
    assert bad.status_code == 400


def test_search_icd10_includes_excludes_fields(seeded_db: Path) -> None:
    client = TestClient(app)
    resp = client.get("/v1/icd10/search?q=plantar+fasciitis&billable_only=true")
    assert resp.status_code == 200
    assert resp.json()["results"][0]["excludes1"] == "Dupuytren (M72.0)"


def test_hybrid_search_endpoint_and_stage5_scrubber_fields(seeded_db: Path) -> None:
    client = TestClient(app)

    # Lay-symptom bridge ("heel pain" -> "plantar fasciitis" -> M67.A*)
    heel = client.get("/v1/icd10/hybrid-search?q=heel+pain&billable_only=true&limit=5")
    assert heel.status_code == 200
    heel_body = heel.json()
    assert "plantar fasciitis" in heel_body["expanded_terms"]
    assert heel_body["items"][0]["code"] == "M67.A02"
    assert heel_body["items"][0]["billable"] is True
    assert "terminology_bridge" in heel_body["items"][0]["match_reasons"]

    # Typo recovery ("fasciits" -> "fasciitis" -> M67.A*)
    typo = client.get("/v1/icd10/hybrid-search?q=fasciits&limit=5")
    assert typo.status_code == 200
    typo_body = typo.json()
    assert "fasciitis" in typo_body["corrected_terms"]
    assert any(item["code"].startswith("M67.A") for item in typo_body["items"])
    assert "trigram_typo_recovery" in typo_body["items"][0]["match_reasons"]

    # Stage 5 claim scrubber response includes denial risk and deleted-code replacements
    scrub = client.post(
        "/v1/claims/scrub",
        json={"icd10_codes": ["M72.2"], "hcpcs_codes": []},
    )
    assert scrub.status_code == 200
    s_body = scrub.json()
    assert s_body["claim_status"] == "FAIL"
    assert s_body["denial_risk_score"] >= 50
    assert s_body["denial_risk_level"] in {"HIGH", "CRITICAL"}
    assert s_body["icd10_results"][0]["suggested_replacements"][0]["code"] == "M67.A02"

    # Web UI serves Stage 5 Hybrid Search and Denial Risk controls
    ui = client.get("/")
    assert ui.status_code == 200
    assert "Hybrid Clinical Search (RRF)" in ui.text
    assert "Denial Risk" in ui.text
