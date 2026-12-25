"""ICD-10-CM + HCPCS claim scrubber with pairwise Excludes1 conflict detection."""

from __future__ import annotations

import csv
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .db import normalize_code_nodot

_SPLIT_CODES_RE = re.compile(r"[;,]+")
_PAREN_GROUP_RE = re.compile(r"\(([^()]+)\)")

# Matches CDC ICD-10-CM base categories including Chapter 17 QA0/QA1 and U07/U09,
# while rejecting plain English parenthetical abbreviations like (HIV), (NOS), (NEC).
_CODE_BASE = r"(?:[A-Z][0-9][0-9A-Z]|QA[0-9])"
_SINGLE_EXCL_RE = re.compile(
    rf"^({_CODE_BASE}(?:\.[0-9A-Z]{{1,4}}-?|\.-|-)?)$"
)
_RANGE_EXCL_RE = re.compile(
    rf"^({_CODE_BASE}(?:\.[0-9A-Z-]{{1,4}})?)\s*-\s*({_CODE_BASE}(?:\.[0-9A-Z-]{{1,4}})?)$"
)

_AUDIT_COLUMNS = ("claim_status", "error_count", "issue_summary", "conflicts")


def normalize_icd10_code(raw: str) -> str:
    """Normalize dotted or dotless ICD-10-CM input (e.g., `z206` -> `Z20.6`)."""
    nodot = normalize_code_nodot(raw)
    if not nodot:
        return ""
    if len(nodot) > 3:
        return f"{nodot[:3]}.{nodot[3:]}"
    return nodot


def normalize_hcpcs_code(raw: str) -> str:
    """Normalize an HCPCS Level II code to stripped uppercase."""
    return raw.strip().upper()


def split_code_field(value: Any) -> list[str]:
    """Split a semicolon- or comma-separated CSV code field into clean tokens."""
    if value is None:
        return []
    text = str(value).strip()
    if not text:
        return []
    return [tok.strip() for tok in _SPLIT_CODES_RE.split(text) if tok.strip()]


def parse_excludes1_patterns(excludes1_text: str) -> list[dict[str, str]]:
    """Extract normalized single/wildcard/range ICD-10 code patterns from `excludes1`.

    Supports CDC tabular formats such as `(B20)`, `(Z21)`, `(E10.-)`, `(A04.7-)`,
    `(C00-C96)`, `(A04.0-A04.4)`, and comma-separated lists like `(C51-C52, C60.-)`.
    """
    if not excludes1_text or not excludes1_text.strip():
        return []

    patterns: list[dict[str, str]] = []
    for clause_raw in excludes1_text.split("|"):
        clause = clause_raw.strip()
        if not clause:
            continue
        for match in _PAREN_GROUP_RE.finditer(clause):
            group_text = match.group(1).strip()
            for item_raw in group_text.split(","):
                item = item_raw.strip().upper()
                if not item:
                    continue

                range_match = _RANGE_EXCL_RE.fullmatch(item)
                if range_match:
                    start_nodot = normalize_code_nodot(range_match.group(1)).rstrip("-")
                    end_nodot = normalize_code_nodot(range_match.group(2)).rstrip("-")
                    if start_nodot and end_nodot and start_nodot <= end_nodot:
                        patterns.append(
                            {
                                "kind": "range",
                                "start": start_nodot,
                                "end": end_nodot,
                                "raw": item,
                                "clause": clause,
                            }
                        )
                    continue

                single_match = _SINGLE_EXCL_RE.fullmatch(item)
                if single_match:
                    prefix_nodot = normalize_code_nodot(single_match.group(1)).rstrip("-")
                    if prefix_nodot:
                        patterns.append(
                            {
                                "kind": "prefix",
                                "prefix": prefix_nodot,
                                "raw": item,
                                "clause": clause,
                            }
                        )

    return patterns


def _pattern_matches_nodot(pattern: Mapping[str, str], candidate_nodot: str) -> bool:
    """Return True if dotless `candidate_nodot` falls within a parsed Excludes1 pattern."""
    if not candidate_nodot:
        return False
    if pattern["kind"] == "prefix":
        prefix = pattern["prefix"]
        return candidate_nodot == prefix or candidate_nodot.startswith(prefix)
    if pattern["kind"] == "range":
        start = pattern["start"]
        end = pattern["end"]
        return candidate_nodot >= start and (
            candidate_nodot <= end or candidate_nodot.startswith(end)
        )
    return False


def scrub_claim(
    conn: sqlite3.Connection,
    icd10_codes: Sequence[str],
    hcpcs_codes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Audit a single claim's ICD-10-CM and HCPCS codes against SQLite rule tables.

    Checks:
    - `UNKNOWN_CODE` (ERROR): code missing from active rules/billing tables.
    - `DELETED_FY2027` (ERROR): code marked `DELETED` in `icd10_fy2027_changes`.
    - `NON_BILLABLE_HEADER` (ERROR): active ICD-10 category/header with `is_billable=0`.
    - `EXCLUDES1_CONFLICT` (ERROR): two ICD-10 codes on the same claim are mutually
      exclusive according to parsed `excludes1` notes.
    """
    raw_icd_list = [c for c in icd10_codes if c is not None and str(c).strip()]
    raw_hcpcs_list = [c for c in (hcpcs_codes or []) if c is not None and str(c).strip()]

    icd_nodots = sorted({normalize_code_nodot(c) for c in raw_icd_list if normalize_code_nodot(c)})
    norm_hcpcs_set = sorted({normalize_hcpcs_code(c) for c in raw_hcpcs_list if normalize_hcpcs_code(c)})

    # Batch-fetch ICD-10 FY 2027 rules.
    rules_by_nodot: dict[str, sqlite3.Row] = {}
    if icd_nodots:
        placeholders = ", ".join("?" for _ in icd_nodots)
        for row in conn.execute(
            f"""
            SELECT code, code_nodot, is_billable, short_description, long_description,
                   excludes1, excludes2
            FROM icd10_fy2027_rules
            WHERE code_nodot IN ({placeholders})
            """,
            icd_nodots,
        ).fetchall():
            rules_by_nodot[row["code_nodot"]] = row

    # Batch-fetch FY 2027 DELETED entries (keyed by dotless code).
    deleted_by_nodot: dict[str, sqlite3.Row] = {}
    if icd_nodots:
        placeholders = ", ".join("?" for _ in icd_nodots)
        for row in conn.execute(
            f"""
            SELECT code, description, section_context
            FROM icd10_fy2027_changes
            WHERE change_type = 'DELETED'
              AND REPLACE(UPPER(code), '.', '') IN ({placeholders})
            """,
            icd_nodots,
        ).fetchall():
            deleted_by_nodot[normalize_code_nodot(row["code"])] = row

    # Batch-fetch HCPCS Level II billing codes.
    hcpcs_by_code: dict[str, sqlite3.Row] = {}
    if norm_hcpcs_set:
        placeholders = ", ".join("?" for _ in norm_hcpcs_set)
        for row in conn.execute(
            f"""
            SELECT code, description
            FROM hcpcs_billing
            WHERE UPPER(code) IN ({placeholders})
            """,
            norm_hcpcs_set,
        ).fetchall():
            hcpcs_by_code[row["code"].upper()] = row

    issues: list[dict[str, Any]] = []
    icd10_results: list[dict[str, Any]] = []
    result_by_nodot: dict[str, dict[str, Any]] = {}
    normalized_icd_codes: list[str] = []
    parsed_excludes_by_nodot: dict[str, list[dict[str, str]]] = {}

    for raw_code in raw_icd_list:
        nodot = normalize_code_nodot(raw_code)
        rule_row = rules_by_nodot.get(nodot)
        deleted_row = deleted_by_nodot.get(nodot)

        if rule_row is not None:
            canonical = rule_row["code"]
            is_billable = bool(rule_row["is_billable"])
            description = rule_row["long_description"] or rule_row["short_description"] or ""
            excludes1 = rule_row["excludes1"] or ""
            excludes2 = rule_row["excludes2"] or ""
            valid = True
        elif deleted_row is not None:
            canonical = deleted_row["code"]
            is_billable = False
            description = deleted_row["description"] or ""
            excludes1 = ""
            excludes2 = ""
            valid = False
        else:
            canonical = normalize_icd10_code(raw_code)
            is_billable = None
            description = None
            excludes1 = ""
            excludes2 = ""
            valid = False

        normalized_icd_codes.append(canonical)
        code_issues: list[dict[str, Any]] = []

        if deleted_row is not None:
            del_desc = (deleted_row["description"] or "").strip()
            msg = f"{canonical} was deleted in FY 2027"
            if del_desc:
                msg += f": {del_desc}."
            else:
                msg += "."
            issue = {
                "code": canonical,
                "code_system": "ICD-10-CM",
                "rule": "DELETED_FY2027",
                "severity": "ERROR",
                "message": msg,
                "detail": del_desc or None,
            }
            code_issues.append(issue)
            issues.append(issue)

        if rule_row is None and deleted_row is None:
            issue = {
                "code": canonical,
                "code_system": "ICD-10-CM",
                "rule": "UNKNOWN_CODE",
                "severity": "ERROR",
                "message": f"ICD-10-CM code '{canonical}' was not found in active FY 2027 rules.",
                "detail": None,
            }
            code_issues.append(issue)
            issues.append(issue)
        elif rule_row is not None and not is_billable:
            issue = {
                "code": canonical,
                "code_system": "ICD-10-CM",
                "rule": "NON_BILLABLE_HEADER",
                "severity": "ERROR",
                "message": (
                    f"{canonical} is a non-billable header/category code; "
                    "submit a more specific billable subcode."
                ),
                "detail": description or None,
            }
            code_issues.append(issue)
            issues.append(issue)

        entry = {
            "input_code": raw_code,
            "normalized_code": canonical,
            "valid": valid,
            "is_billable": is_billable,
            "deleted_fy2027": deleted_row is not None,
            "description": description,
            "excludes1": excludes1,
            "excludes2": excludes2,
            "severity": "ERROR" if code_issues else "OK",
            "issues": code_issues,
        }
        icd10_results.append(entry)
        if nodot not in result_by_nodot:
            result_by_nodot[nodot] = entry
        if nodot not in parsed_excludes_by_nodot and excludes1:
            parsed_excludes_by_nodot[nodot] = parse_excludes1_patterns(excludes1)

    # Pairwise Excludes1 conflict detection across unique submitted ICD-10 codes.
    ordered_unique_nodots: list[str] = []
    for raw_code in raw_icd_list:
        nodot = normalize_code_nodot(raw_code)
        if nodot and nodot not in ordered_unique_nodots:
            ordered_unique_nodots.append(nodot)

    conflicts: list[dict[str, Any]] = []
    for i, nodot_a in enumerate(ordered_unique_nodots):
        for nodot_b in ordered_unique_nodots[i + 1 :]:
            code_a = result_by_nodot[nodot_a]["normalized_code"]
            code_b = result_by_nodot[nodot_b]["normalized_code"]
            matched_rules: list[str] = []

            for pat in parsed_excludes_by_nodot.get(nodot_a, ()):
                if _pattern_matches_nodot(pat, nodot_b):
                    desc = f"{code_a} excludes {code_b} via ({pat['raw']})"
                    if desc not in matched_rules:
                        matched_rules.append(desc)

            for pat in parsed_excludes_by_nodot.get(nodot_b, ()):
                if _pattern_matches_nodot(pat, nodot_a):
                    desc = f"{code_b} excludes {code_a} via ({pat['raw']})"
                    if desc not in matched_rules:
                        matched_rules.append(desc)

            if not matched_rules:
                continue

            conflict_msg = (
                f"Excludes1 conflict: {code_a} and {code_b} are mutually exclusive "
                f"({'; '.join(matched_rules)})."
            )
            conflict = {
                "code_a": code_a,
                "code_b": code_b,
                "rule": "EXCLUDES1_CONFLICT",
                "severity": "ERROR",
                "matched_rules": matched_rules,
                "message": conflict_msg,
            }
            conflicts.append(conflict)

            issue = {
                "code": f"{code_a} / {code_b}",
                "code_system": "ICD-10-CM",
                "rule": "EXCLUDES1_CONFLICT",
                "severity": "ERROR",
                "message": conflict_msg,
                "detail": "; ".join(matched_rules),
            }
            issues.append(issue)

            for entry in icd10_results:
                if normalize_code_nodot(entry["normalized_code"]) in (nodot_a, nodot_b):
                    entry["issues"].append(issue)
                    entry["severity"] = "ERROR"

    # Scrub HCPCS Level II codes.
    hcpcs_results: list[dict[str, Any]] = []
    normalized_hcpcs_codes: list[str] = []
    for raw_code in raw_hcpcs_list:
        norm = normalize_hcpcs_code(raw_code)
        normalized_hcpcs_codes.append(norm)
        hrow = hcpcs_by_code.get(norm)
        if hrow is not None:
            hcpcs_results.append(
                {
                    "input_code": raw_code,
                    "normalized_code": hrow["code"],
                    "valid": True,
                    "description": hrow["description"] or "",
                    "severity": "OK",
                    "issues": [],
                }
            )
        else:
            issue = {
                "code": norm,
                "code_system": "HCPCS",
                "rule": "UNKNOWN_CODE",
                "severity": "ERROR",
                "message": f"HCPCS code '{norm}' was not found in hcpcs_billing.",
                "detail": None,
            }
            issues.append(issue)
            hcpcs_results.append(
                {
                    "input_code": raw_code,
                    "normalized_code": norm,
                    "valid": False,
                    "description": None,
                    "severity": "ERROR",
                    "issues": [issue],
                }
            )

    error_count = sum(1 for item in issues if item["severity"] == "ERROR")
    warning_count = sum(1 for item in issues if item["severity"] == "WARNING")
    claim_status = "FAIL" if error_count > 0 else "PASS"

    return {
        "claim_status": claim_status,
        "error_count": error_count,
        "warning_count": warning_count,
        "icd10_codes": normalized_icd_codes,
        "hcpcs_codes": normalized_hcpcs_codes,
        "issues": issues,
        "icd10_results": icd10_results,
        "hcpcs_results": hcpcs_results,
        "conflicts": conflicts,
    }


def _summarize_issues(report: Mapping[str, Any]) -> str:
    """Format a concise semicolon-separated summary of claim issues."""
    issues = report.get("issues", [])
    if not issues:
        return "OK"
    parts: list[str] = []
    for item in issues:
        detail = item.get("detail")
        if item["rule"] == "DELETED_FY2027" and detail:
            parts.append(f"{item['rule']}:{item['code']} ({detail})")
        else:
            parts.append(f"{item['rule']}:{item['code']}")
    return "; ".join(parts)


def _summarize_conflicts(report: Mapping[str, Any]) -> str:
    """Format pairwise Excludes1 conflicts for CSV output."""
    conflicts = report.get("conflicts", [])
    if not conflicts:
        return ""
    return "; ".join(
        f"{c['code_a']} vs {c['code_b']} (Excludes1)" for c in conflicts
    )


def scrub_csv_rows(
    conn: sqlite3.Connection,
    rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Audit an iterable of claim row dicts and append scrubber audit columns."""
    audited: list[dict[str, Any]] = []
    for row in rows:
        icd_codes = split_code_field(row.get("icd10_codes", ""))
        hcpcs_codes = split_code_field(row.get("hcpcs_codes", ""))
        report = scrub_claim(conn, icd10_codes=icd_codes, hcpcs_codes=hcpcs_codes)

        out_row = dict(row)
        out_row["claim_status"] = report["claim_status"]
        out_row["error_count"] = report["error_count"]
        out_row["issue_summary"] = _summarize_issues(report)
        out_row["conflicts"] = _summarize_conflicts(report)
        audited.append(out_row)

    return audited


def get_scrubbed_csv_fieldnames(
    input_fieldnames: Sequence[str] | None,
) -> list[str]:
    """Build output CSV headers preserving input columns plus audit columns."""
    base = [f for f in (input_fieldnames or ("claim_id", "icd10_codes", "hcpcs_codes")) if f]
    result = list(base)
    for col in _AUDIT_COLUMNS:
        if col not in result:
            result.append(col)
    return result


def scrub_csv_file(
    conn: sqlite3.Connection,
    input_path: Path | str,
    output_path: Path | str,
) -> list[dict[str, Any]]:
    """Read a claims CSV, scrub every row, and write the audited UTF-8 CSV."""
    in_path = Path(input_path)
    out_path = Path(output_path)

    with in_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or "icd10_codes" not in reader.fieldnames:
            raise ValueError(
                f"Input CSV '{in_path}' must include an 'icd10_codes' header column."
            )
        fieldnames = get_scrubbed_csv_fieldnames(reader.fieldnames)
        audited_rows = scrub_csv_rows(conn, reader)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(audited_rows)

    return audited_rows
