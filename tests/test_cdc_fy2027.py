"""Unit tests for the CDC FY 2027 parser, caching, crosswalk backfill, and exports."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

from scraper.cdc_fy2027 import (
    download_cdc_fy2027_archives,
    find_zip_member,
    format_icd10_code,
    merge_fy2027_rules,
    parse_addenda_text,
    parse_order_file,
    parse_tabular_xml,
)
from scraper.db import (
    export_crosswalk_csv,
    export_fy2027_changes_csv,
    export_fy2027_rules_csv,
    export_specialty_pitch_csv,
    get_connection,
    init_db,
    upsert_fy2027_changes,
    upsert_fy2027_rules,
    upsert_icd10_records,
    upsert_terminology_records,
)
from scraper.harvester import MedCodeHarvester

SAMPLE_ORDER = "\n".join(
    [
        (
            "00838 B20     1 Human immunodeficiency virus [HIV] disease                   "
            "Human immunodeficiency virus [HIV] disease"
        ),
        (
            "21183 M67     0 Other disorders of synovium and tendon                       "
            "Other disorders of synovium and tendon"
        ),
        (
            "21186 M67A02  1 Plantar fasciitis, left foot                                 "
            "Plantar fasciitis, left foot"
        ),
        (
            "96839 Z206    1 Contact w and (suspected) exposure to human immunodef virus  "
            "Contact with and (suspected) exposure to human immunodeficiency virus [HIV]"
        ),
        (
            "99000 S00001A 1 Abrasion of test site, initial encounter                     "
            "Abrasion of test site, initial encounter"
        ),
    ]
)

SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ICD10CM.tabular>
  <chapter>
    <name>13</name>
    <desc>Diseases of the musculoskeletal system and connective tissue (M00-M99)</desc>
    <section id="M65-M67">
      <desc>Disorders of synovium and tendon (M65-M67)</desc>
      <diag>
        <name>M67</name>
        <desc>Other disorders of synovium and tendon</desc>
        <excludes1>
          <note>palmar fascial fibromatosis [Dupuytren] (M72.0)</note>
          <note>tendinitis NOS (M77.9-)</note>
        </excludes1>
        <diag>
          <name>M67.A</name>
          <desc>Plantar fasciitis</desc>
          <diag>
            <name>M67.A02</name>
            <desc>Plantar fasciitis, left foot</desc>
          </diag>
        </diag>
      </diag>
    </section>
  </chapter>
  <chapter>
    <name>21</name>
    <desc>Factors influencing health status (Z00-Z99)</desc>
    <section id="Z20-Z29">
      <desc>Persons with potential health hazards (Z20-Z29)</desc>
      <diag>
        <name>Z20</name>
        <desc>Contact with and exposure to communicable diseases</desc>
        <excludes1>
          <note>carrier of infectious disease (Z22.-)</note>
        </excludes1>
        <excludes2>
          <note>personal history of infectious diseases (Z86.1-)</note>
        </excludes2>
        <diag>
          <name>Z20.6</name>
          <desc>Contact with and (suspected) exposure to HIV</desc>
          <inclusionTerm>
            <note>HIV exposure NOS</note>
          </inclusionTerm>
          <excludes1>
            <note>HIV infection status (Z21)</note>
          </excludes1>
        </diag>
      </diag>
    </section>
  </chapter>
  <chapter>
    <name>19</name>
    <desc>Injury, poisoning (S00-T88)</desc>
    <section id="S00">
      <desc>Superficial injury of head (S00)</desc>
      <diag>
        <name>S00.00</name>
        <desc>Superficial injury of test site</desc>
        <excludes2>
          <note>open wound (S01.-)</note>
        </excludes2>
      </diag>
    </section>
  </chapter>
</ICD10CM.tabular>
"""

SAMPLE_ADDENDA = "\n".join(
    [
        (
            "Delete:      1 D691    Qualitative platelet defects"
            "                                 Qualitative platelet defects"
        ),
        (
            "Add:         0 D691    Qualitative platelet defects"
            "                                 Qualitative platelet defects"
        ),
        (
            "Add:         1 M67A02  Plantar fasciitis, left foot"
            "                                 Plantar fasciitis, left foot"
        ),
        (
            "Revise from: 1 L02232  Carbuncle of back [any part, except buttock]"
            "                 Carbuncle of back [any part, except buttock]"
        ),
        (
            "Revise to:   1 L02232  Carbuncle of back [any part, except buttock and flank]"
            "       Carbuncle of back [any part, except buttock and flank]"
        ),
        "",
        "Headers",
        "  23467 headers in icd10cm_order_2026.txt",
        "  23524 headers in icd10cm_order_2027.txt",
        (
            "Add:         1 SHOULD_NOT_PARSE  Ignored footer line"
            "                                Ignored footer line"
        ),
    ]
)


def _make_zip_bytes(member_name: str, content: bytes = b"ok") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(member_name, content)
    return buf.getvalue()


def test_format_icd10_code() -> None:
    assert format_icd10_code("B20") == "B20"
    assert format_icd10_code("Z206") == "Z20.6"
    assert format_icd10_code("m67a02") == "M67.A02"
    assert format_icd10_code("T78.3XXA") == "T78.3XXA"


def test_parse_order_file_and_tabular_xml_inheritance() -> None:
    order_records = parse_order_file(SAMPLE_ORDER)
    assert len(order_records) == 5
    by_code = {r["code"]: r for r in order_records}
    assert by_code["B20"]["is_billable"] == 1
    assert by_code["M67"]["is_billable"] == 0
    assert by_code["M67.A02"]["code_nodot"] == "M67A02"
    assert by_code["M67.A02"]["long_description"] == "Plantar fasciitis, left foot"

    tabular_map = parse_tabular_xml(SAMPLE_XML)
    merged = {
        r["code"]: r
        for r in merge_fy2027_rules(order_records, tabular_map, fetched_at="2026-12-24T00:00:00Z")
    }

    # M67.A02 inherits M67's excludes1 rule.
    assert "Dupuytren" in merged["M67.A02"]["excludes1"]
    assert "tendinitis NOS" in merged["M67.A02"]["excludes1"]
    assert merged["M67.A02"]["is_billable"] == 1

    # Z20.6 prepends its own excludes1 ahead of Z20's inherited excludes1.
    z206 = merged["Z20.6"]
    assert z206["excludes1"] == (
        "HIV infection status (Z21) | carrier of infectious disease (Z22.-)"
    )
    assert z206["excludes2"] == "personal history of infectious diseases (Z86.1-)"
    assert z206["inclusion_terms"] == "HIV exposure NOS"

    # 7th-char expanded code not explicit in XML inherits from nearest ancestor prefix.
    assert merged["S00.001A"]["excludes2"] == "open wound (S01.-)"
    assert merged["S00.001A"]["inclusion_terms"] == ""


def test_parse_addenda_text_pairs_revisions_and_stops_at_footer() -> None:
    tabular_map = parse_tabular_xml(SAMPLE_XML)
    changes = parse_addenda_text(
        SAMPLE_ADDENDA, tabular_map=tabular_map, fetched_at="2026-12-24T00:00:00Z"
    )
    assert len(changes) == 4
    by_key = {(c["code"], c["change_type"]): c for c in changes}

    assert ("D69.1", "DELETED") in by_key
    assert ("D69.1", "ADDED") in by_key
    assert by_key[("D69.1", "ADDED")]["section_context"].startswith("[Header]")

    m67 = by_key[("M67.A02", "ADDED")]
    assert m67["description"] == "Plantar fasciitis, left foot"
    assert "Ch 13:" in m67["section_context"]

    rev = by_key[("L02.232", "REVISED")]
    assert "except buttock and flank" in rev["description"]
    assert "(was: Carbuncle of back [any part, except buttock])" in rev["description"]

    assert ("SHOULD_NOT_PARSE", "ADDED") not in by_key


def test_find_zip_member_and_download_cache(tmp_path: Path) -> None:
    zip_bytes = _make_zip_bytes(
        "icd10cm-table-and-index-2027/icd10cm-tabular_-2027.xml", b"<root/>"
    )
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        found = find_zip_member(zf, "*tabular*2027*.xml")
    assert found == "icd10cm-table-and-index-2027/icd10cm-tabular_-2027.xml"

    session = MagicMock()
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status.return_value = None
    resp.iter_content.return_value = [zip_bytes]
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    session.get.return_value = resp

    archives = {"tabular": "icd10cm-table-and-index-2027.zip"}
    # First call downloads.
    paths = download_cdc_fy2027_archives(
        cache_dir=tmp_path,
        force_download=False,
        archives=archives,
        session=session,
    )
    assert paths["tabular"].exists()
    assert session.get.call_count == 1

    # Second call reuses cache without hitting HTTP.
    download_cdc_fy2027_archives(
        cache_dir=tmp_path,
        force_download=False,
        archives=archives,
        session=session,
    )
    assert session.get.call_count == 1

    # force_download=True re-downloads.
    download_cdc_fy2027_archives(
        cache_dir=tmp_path,
        force_download=True,
        archives=archives,
        session=session,
    )
    assert session.get.call_count == 2


def test_fy2027_upserts_backfill_and_upgraded_exports(tmp_path: Path) -> None:
    conn = get_connection(tmp_path / "fy2027.db")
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
                    "primary_name": "HIV - Congenital",
                    "consumer_name": "HIV - Congenital",
                    "icd10_codes": "B20; P35.8; E10.9",
                    "synonyms": "congenital HIV",
                    "fetched_at": "2026-12-24T00:00:00Z",
                }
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
                    "chapter_desc": "Certain infectious diseases",
                    "includes": "AIDS",
                    "inclusion_terms": "",
                    "excludes1": "asymptomatic HIV (Z21)",
                    "excludes2": "",
                    "code_first": "O98.7-",
                    "use_additional_code": "code(s) to identify all manifestations",
                    "fetched_at": "2026-12-24T00:00:00Z",
                },
                {
                    "code": "P35.8",
                    "code_nodot": "P358",
                    "is_billable": 1,
                    "short_description": "Other congenital viral diseases",
                    "long_description": "Other congenital viral diseases",
                    "chapter_desc": "Certain conditions originating in the perinatal period",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "",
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
                    "chapter_desc": "Musculoskeletal",
                    "includes": "",
                    "inclusion_terms": "",
                    "excludes1": "Dupuytren (M72.0)",
                    "excludes2": "",
                    "code_first": "",
                    "use_additional_code": "",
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
                    "section_context": "[Billable] Ch 13: Disorders of synovium and tendon",
                    "fetched_at": "2026-12-24T00:00:00Z",
                }
            ],
        )

        # Backfill resolves P35.8 from icd10_fy2027_rules and E10.9 from mocked NLM API.
        mock_client = MagicMock()
        mock_client.search.return_value = (
            1,
            ["E10.9"],
            None,
            [["E10.9", "Type 1 diabetes mellitus without complications"]],
        )
        harvester = MedCodeHarvester(client=mock_client)
        resolved = harvester.backfill_missing_icd10_codes(conn)
        assert resolved == 2

        cw_path = tmp_path / "client_sample_crosswalk.csv"
        cw_count = export_crosswalk_csv(conn, cw_path)
        assert cw_count == 3

        with cw_path.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert [r["icd10_code"] for r in rows] == ["B20", "E10.9", "P35.8"]
        assert rows[0]["is_billable"] == "1"
        assert rows[0]["excludes1"] == "asymptomatic HIV (Z21)"
        assert rows[0]["use_additional_code"] == "code(s) to identify all manifestations"
        # E10.9 was backfilled from NLM API only (not in FY 2027 fixture).
        assert rows[1]["is_billable"] == ""

        rules_csv = tmp_path / "fy2027_icd10_full_rules.csv"
        assert export_fy2027_rules_csv(conn, rules_csv) == 3

        changes_csv = tmp_path / "fy2027_changes_summary.csv"
        assert export_fy2027_changes_csv(conn, changes_csv) == 1

        pitch_csv = tmp_path / "client_specialty_pitch.csv"
        assert export_specialty_pitch_csv(conn, ["B20", "M67"], pitch_csv) == 2
        with pitch_csv.open(encoding="utf-8", newline="") as fh:
            pitch_rows = list(csv.DictReader(fh))
        assert [r["code"] for r in pitch_rows] == ["B20", "M67.A02"]
    finally:
        conn.close()
