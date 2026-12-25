"""Automated Data Health & Quality Gate for medcode-pipeline."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .config import HEALTH_REPORT_PATH
from .db import get_table_counts

ICD10_CODE_RE = re.compile(
    r"^(?:[A-Z][0-9][0-9A-Z]|QA[0-9])(?:\.[0-9A-Z]{1,4})?$"
)
HCPCS_CODE_RE = re.compile(r"^[A-V][0-9]{4}$")
_CODE_SPLIT_RE = re.compile(r"[,;]+")
_MAX_EXAMPLES = 15


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _is_blank(value: Any) -> bool:
    return value is None or not str(value).strip()


def run_health_check(
    conn: sqlite3.Connection,
    output_path: Path | str | None = HEALTH_REPORT_PATH,
) -> dict[str, Any]:
    """Run format, completeness, and crosswalk audits; return and optionally save JSON report."""
    table_counts = get_table_counts(conn)

    # 1. ICD-10-CM FY 2027 format integrity + completeness.
    icd_total = 0
    icd_valid = 0
    icd_empty_desc = 0
    icd_invalid_examples: list[str] = []
    fy_rules_status: dict[str, int] = {}

    for row in conn.execute(
        "SELECT code, is_billable, long_description FROM icd10_fy2027_rules ORDER BY code ASC"
    ):
        icd_total += 1
        code = (row["code"] or "").strip()
        fy_rules_status[code.upper()] = int(row["is_billable"])
        if ICD10_CODE_RE.fullmatch(code):
            icd_valid += 1
        elif len(icd_invalid_examples) < _MAX_EXAMPLES:
            icd_invalid_examples.append(code)
        if _is_blank(row["long_description"]):
            icd_empty_desc += 1

    # 2. HCPCS Level II format integrity + completeness.
    hcpcs_total = 0
    hcpcs_standard = 0
    hcpcs_empty_desc = 0
    hcpcs_non_standard_examples: list[str] = []

    for row in conn.execute(
        "SELECT code, description FROM hcpcs_billing ORDER BY code ASC"
    ):
        hcpcs_total += 1
        code = (row["code"] or "").strip()
        if HCPCS_CODE_RE.fullmatch(code):
            hcpcs_standard += 1
        elif len(hcpcs_non_standard_examples) < _MAX_EXAMPLES:
            hcpcs_non_standard_examples.append(code)
        if _is_blank(row["description"]):
            hcpcs_empty_desc += 1

    # 3. FY 2027 deleted codes lookup.
    deleted_fy2027: dict[str, str] = {}
    for row in conn.execute(
        """
        SELECT code, description
        FROM icd10_fy2027_changes
        WHERE change_type = 'DELETED'
        """
    ):
        code = (row["code"] or "").strip()
        if code:
            deleted_fy2027[code.upper()] = (row["description"] or "").strip()

    # 4. Medical terminology integrity, completeness, and crosswalk audit.
    term_total = 0
    term_empty_primary_name = 0
    term_empty_consumer_name = 0
    conditions_with_icd10 = 0
    conditions_without_icd10 = 0
    trailing_qmark_rows = 0
    trailing_qmark_examples: list[dict[str, str]] = []

    total_refs = 0
    active_billable_matches = 0
    non_billable_header_matches = 0
    deprecated_fy2027_matches = 0
    unresolved_refs = 0
    deprecated_examples: list[dict[str, str]] = []
    unresolved_examples: list[dict[str, str]] = []

    for row in conn.execute(
        """
        SELECT primary_name, consumer_name, icd10_codes
        FROM medical_terminology
        ORDER BY primary_name COLLATE NOCASE ASC
        """
    ):
        term_total += 1
        primary_name = (row["primary_name"] or "").strip()
        raw_codes = (row["icd10_codes"] or "").strip()

        if _is_blank(primary_name):
            term_empty_primary_name += 1
        if _is_blank(row["consumer_name"]):
            term_empty_consumer_name += 1

        if "?" in raw_codes:
            trailing_qmark_rows += 1
            if len(trailing_qmark_examples) < _MAX_EXAMPLES:
                trailing_qmark_examples.append(
                    {"primary_name": primary_name, "icd10_codes": raw_codes}
                )

        tokens = [t.strip() for t in _CODE_SPLIT_RE.split(raw_codes) if t.strip()]
        if not tokens:
            conditions_without_icd10 += 1
            continue
        conditions_with_icd10 += 1

        for token in tokens:
            total_refs += 1
            key = token.upper()
            if key in fy_rules_status:
                if fy_rules_status[key] == 1:
                    active_billable_matches += 1
                else:
                    non_billable_header_matches += 1
            elif key in deleted_fy2027:
                deprecated_fy2027_matches += 1
                if len(deprecated_examples) < _MAX_EXAMPLES:
                    deprecated_examples.append(
                        {
                            "code": token,
                            "condition": primary_name,
                            "deleted_description": deleted_fy2027[key],
                        }
                    )
            else:
                unresolved_refs += 1
                if len(unresolved_examples) < _MAX_EXAMPLES:
                    unresolved_examples.append(
                        {
                            "code": token,
                            "condition": primary_name,
                        }
                    )

    # 5. Transparent health score (0.0 - 100.0).
    icd_format_pts = 15.0 * (icd_valid / icd_total) if icd_total > 0 else 0.0
    hcpcs_format_pts = 10.0 * (hcpcs_standard / hcpcs_total) if hcpcs_total > 0 else 0.0
    qmark_format_pts = (
        5.0 * ((term_total - trailing_qmark_rows) / term_total) if term_total > 0 else 0.0
    )
    format_integrity_pts = icd_format_pts + hcpcs_format_pts + qmark_format_pts

    icd_complete_ratio = ((icd_total - icd_empty_desc) / icd_total) if icd_total > 0 else 0.0
    hcpcs_complete_ratio = (
        ((hcpcs_total - hcpcs_empty_desc) / hcpcs_total) if hcpcs_total > 0 else 0.0
    )
    term_complete_ratio = (
        ((term_total - term_empty_consumer_name) / term_total) if term_total > 0 else 0.0
    )
    completeness_pts = 25.0 * (
        (icd_complete_ratio + hcpcs_complete_ratio + term_complete_ratio) / 3.0
    )

    crosswalk_pts = (
        30.0
        * (active_billable_matches + 0.75 * non_billable_header_matches)
        / total_refs
        if total_refs > 0
        else 0.0
    )

    coverage_pts = (
        (5.0 if icd_total > 0 else 0.0)
        + (5.0 if hcpcs_total > 0 else 0.0)
        + (5.0 if term_total > 0 else 0.0)
    )

    raw_score = format_integrity_pts + completeness_pts + crosswalk_pts + coverage_pts
    health_score = round(min(100.0, max(0.0, raw_score)), 2)

    if health_score >= 90.0:
        status = "healthy"
    elif health_score >= 70.0:
        status = "warning"
    else:
        status = "degraded"

    report: dict[str, Any] = {
        "generated_at": _utc_now_iso(),
        "status": status,
        "health_score": health_score,
        "score_breakdown": {
            "format_integrity": {
                "score": round(format_integrity_pts, 2),
                "max": 30.0,
                "icd10_valid_codes": round(icd_format_pts, 2),
                "hcpcs_standard_codes": round(hcpcs_format_pts, 2),
                "zero_trailing_qmarks": round(qmark_format_pts, 2),
            },
            "completeness": {
                "score": round(completeness_pts, 2),
                "max": 25.0,
            },
            "crosswalk_resolution": {
                "score": round(crosswalk_pts, 2),
                "max": 30.0,
            },
            "catalog_coverage": {
                "score": round(coverage_pts, 2),
                "max": 15.0,
            },
        },
        "table_counts": table_counts,
        "format_integrity": {
            "icd10_fy2027_rules": {
                "total": icd_total,
                "valid": icd_valid,
                "invalid": icd_total - icd_valid,
                "invalid_examples": icd_invalid_examples,
            },
            "hcpcs_billing": {
                "total": hcpcs_total,
                "standard": hcpcs_standard,
                "non_standard": hcpcs_total - hcpcs_standard,
                "non_standard_examples": hcpcs_non_standard_examples,
            },
            "medical_terminology_qmarks": {
                "total_rows": term_total,
                "rows_with_qmark": trailing_qmark_rows,
                "examples": trailing_qmark_examples,
            },
        },
        "completeness": {
            "icd10_fy2027_empty_descriptions": icd_empty_desc,
            "hcpcs_empty_descriptions": hcpcs_empty_desc,
            "terminology_empty_primary_names": term_empty_primary_name,
            "terminology_empty_consumer_names": term_empty_consumer_name,
            "terminology_conditions_without_icd10": conditions_without_icd10,
        },
        "crosswalk_audit": {
            "total_terminology_conditions": term_total,
            "conditions_with_icd10_codes": conditions_with_icd10,
            "total_icd10_references": total_refs,
            "active_billable_matches": active_billable_matches,
            "non_billable_header_matches": non_billable_header_matches,
            "deprecated_fy2027_matches": deprecated_fy2027_matches,
            "unresolved_code_references": unresolved_refs,
            "deprecated_examples": deprecated_examples,
            "unresolved_examples": unresolved_examples,
        },
    }

    if output_path is not None:
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    return report


def format_health_report_summary(report: Mapping[str, Any]) -> str:
    """Format a health check report dict as a concise terminal summary."""
    fi = report["format_integrity"]
    comp = report["completeness"]
    cw = report["crosswalk_audit"]
    tc = report["table_counts"]
    sb = report["score_breakdown"]

    lines = [
        "=== medcode-pipeline Data Health Report ===",
        f"Status       : {report['status'].upper()}",
        f"Health Score : {report['health_score']:.2f} / 100.00",
        (
            "  Breakdown  : "
            f"Format {sb['format_integrity']['score']:.2f}/30 | "
            f"Completeness {sb['completeness']['score']:.2f}/25 | "
            f"Crosswalk {sb['crosswalk_resolution']['score']:.2f}/30 | "
            f"Coverage {sb['catalog_coverage']['score']:.2f}/15"
        ),
        "",
        "Table Counts:",
        f"  icd10_fy2027_rules   : {tc.get('icd10_fy2027_rules', 0)}",
        f"  icd10_fy2027_changes : {tc.get('icd10_fy2027_changes', 0)}",
        f"  hcpcs_billing        : {tc.get('hcpcs_billing', 0)}",
        f"  medical_terminology  : {tc.get('medical_terminology', 0)}",
        f"  icd10_diagnosis      : {tc.get('icd10_diagnosis', 0)}",
        "",
        "Format Integrity:",
        (
            f"  ICD-10 FY2027 valid  : {fi['icd10_fy2027_rules']['valid']}/"
            f"{fi['icd10_fy2027_rules']['total']} "
            f"(invalid: {fi['icd10_fy2027_rules']['invalid']})"
        ),
        (
            f"  HCPCS standard A-V   : {fi['hcpcs_billing']['standard']}/"
            f"{fi['hcpcs_billing']['total']} "
            f"(non-standard: {fi['hcpcs_billing']['non_standard']})"
        ),
        (
            f"  Terminology with '?' : {fi['medical_terminology_qmarks']['rows_with_qmark']}/"
            f"{fi['medical_terminology_qmarks']['total_rows']}"
        ),
        "",
        "Completeness (empty/whitespace):",
        f"  icd10_fy2027_rules   : {comp['icd10_fy2027_empty_descriptions']}",
        f"  hcpcs_billing        : {comp['hcpcs_empty_descriptions']}",
        f"  medical_terminology  : {comp['terminology_empty_consumer_names']} empty consumer names "
        f"({comp['terminology_conditions_without_icd10']} without ICD-10 codes)",
        "",
        "Crosswalk Audit (Terminology -> FY 2027):",
        f"  Conditions audited   : {cw['total_terminology_conditions']} "
        f"({cw['conditions_with_icd10_codes']} with codes)",
        f"  Total code refs      : {cw['total_icd10_references']}",
        f"  Active billable      : {cw['active_billable_matches']}",
        f"  Non-billable headers : {cw['non_billable_header_matches']}",
        f"  Deprecated FY 2027   : {cw['deprecated_fy2027_matches']}",
        f"  Unresolved/unknown   : {cw['unresolved_code_references']}",
    ]

    if cw["deprecated_examples"]:
        lines.append("  Deprecated examples  :")
        for ex in cw["deprecated_examples"][:10]:
            lines.append(
                f"    - {ex['code']} ({ex['condition']}): {ex['deleted_description']}"
            )
    if cw["unresolved_examples"]:
        lines.append("  Unresolved examples  :")
        for ex in cw["unresolved_examples"][:10]:
            lines.append(f"    - {ex['code']} ({ex['condition']})")

    return "\n".join(lines)
