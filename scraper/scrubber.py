"""ICD-10-CM + HCPCS Clinical Rules Engine v2 & Claim Scrubber.

Evaluates unknown codes, FY 2027 deleted codes (with deterministic replacement
suggestions), non-billable headers, pairwise Excludes1 conflicts, Excludes2
clinical documentation notes, Code First etiology/manifestation sequencing,
Use Additional Code recommendations, duplicate codes, and transparent denial
risk scoring.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .db import normalize_code_nodot
from .replacements import suggest_replacements

_SPLIT_CODES_RE = re.compile(r"[;,]+")
_PAREN_GROUP_RE = re.compile(r"\(([^()]+)\)")

# Matches CDC ICD-10-CM base categories including Chapter 17 QA0/QA1, U07/U09,
# and alphanumeric range endpoints like O9A, I5A, J4B, K6A, while rejecting
# plain English parenthetical abbreviations like (HIV), (NOS), (NEC), (CKD).
_CODE_BASE = r"(?:[A-Z][0-9][0-9A-Z]|QA[0-9])"
_SINGLE_RULE_CODE_RE = re.compile(rf"^({_CODE_BASE}(?:\.[0-9A-Z]{{1,4}}-?|\.-|-)?)$")
_RANGE_RULE_CODE_RE = re.compile(
    rf"^({_CODE_BASE}(?:\.[0-9A-Z-]{{1,4}}|-)?)\s*-\s*({_CODE_BASE}(?:\.[0-9A-Z-]{{1,4}}|-)?)$"
)

_CONDITIONAL_CODE_FIRST_RE = re.compile(
    r"\b(?:if\s+applicable|if\s+known|where\s+applicable)\b", re.I
)

# Keep existing CSV column order first for 100% backward compatibility, appending v2 risk columns.
_AUDIT_COLUMNS = (
    "claim_status",
    "error_count",
    "issue_summary",
    "conflicts",
    "warning_count",
    "denial_risk_score",
    "denial_risk_level",
)

_RULE_RISK_WEIGHTS: dict[str, int] = {
    "UNKNOWN_CODE": 35,
    "DELETED_FY2027": 35,
    "EXCLUDES1_CONFLICT": 35,
    "NON_BILLABLE_HEADER": 30,
    "CODE_FIRST_VIOLATION": 30,
}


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


def parse_rule_code_patterns(rule_text: str) -> list[dict[str, str]]:
    """Extract normalized single/wildcard/range ICD-10 code patterns from clinical notes.

    Supports CDC tabular formats across `excludes1`, `excludes2`, `code_first`, and
    `use_additional_code` such as `(B20)`, `(Z21)`, `(E10.-)`, `(A04.7-)`, `(C00-C96)`,
    `(O00-O9A)`, `(E00-E03.-)`, and comma-separated lists like `(C51-C52, C60.-)`,
    while ignoring plain-text abbreviations like `(HIV)`, `(NOS)`, `(NEC)`.
    """
    if not rule_text or not rule_text.strip():
        return []

    patterns: list[dict[str, str]] = []
    for clause_raw in rule_text.split("|"):
        clause = clause_raw.strip()
        if not clause:
            continue
        for match in _PAREN_GROUP_RE.finditer(clause):
            group_text = match.group(1).strip()
            for item_raw in group_text.split(","):
                item = item_raw.strip().upper()
                if not item:
                    continue
                # Strip optional trailing prose inside parens like "T36-T65 WITH FIFTH-CHARACTER 5"
                item_token = item.split()[0].rstrip(".;:") if " " in item else item
                if " - " in item or (
                    "-" in item and " " in item and _RANGE_RULE_CODE_RE.fullmatch(item)
                ):
                    item_token = item

                range_match = _RANGE_RULE_CODE_RE.fullmatch(item_token)
                if range_match:
                    start_nodot = normalize_code_nodot(range_match.group(1)).rstrip("-")
                    end_nodot = normalize_code_nodot(range_match.group(2)).rstrip("-")
                    if start_nodot and end_nodot and start_nodot <= end_nodot:
                        patterns.append(
                            {
                                "kind": "range",
                                "start": start_nodot,
                                "end": end_nodot,
                                "raw": item_token,
                                "clause": clause,
                            }
                        )
                    continue

                single_match = _SINGLE_RULE_CODE_RE.fullmatch(item_token)
                if single_match:
                    prefix_nodot = normalize_code_nodot(single_match.group(1)).rstrip("-")
                    if prefix_nodot:
                        patterns.append(
                            {
                                "kind": "prefix",
                                "prefix": prefix_nodot,
                                "raw": item_token,
                                "clause": clause,
                            }
                        )

    return patterns


def parse_excludes1_patterns(excludes1_text: str) -> list[dict[str, str]]:
    """Backward-compatible wrapper around `parse_rule_code_patterns`."""
    return parse_rule_code_patterns(excludes1_text)


def _pattern_matches_nodot(pattern: Mapping[str, str], candidate_nodot: str) -> bool:
    """Return True if dotless `candidate_nodot` falls within a parsed clinical pattern."""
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


def _entry_severity(code_issues: Sequence[Mapping[str, Any]]) -> str:
    """Compute aggregate per-code severity (`ERROR` > `WARNING` > `INFO` > `OK`)."""
    severities = {iss.get("severity") for iss in code_issues}
    if "ERROR" in severities:
        return "ERROR"
    if "WARNING" in severities:
        return "WARNING"
    if "INFO" in severities:
        return "INFO"
    return "OK"


def compute_denial_risk(issues: Sequence[Mapping[str, Any]]) -> tuple[int, str]:
    """Compute deterministic `(denial_risk_score, denial_risk_level)` from claim issues."""
    raw_score = 0
    for item in issues:
        severity = item.get("severity")
        rule = str(item.get("rule") or "")
        if severity == "ERROR":
            raw_score += _RULE_RISK_WEIGHTS.get(rule, 30)
        elif severity == "WARNING":
            raw_score += 10

    score = min(100, max(0, raw_score))
    if score >= 80:
        level = "CRITICAL"
    elif score >= 50:
        level = "HIGH"
    elif score >= 20:
        level = "MEDIUM"
    else:
        level = "LOW"
    return score, level


def scrub_claim(
    conn: sqlite3.Connection,
    icd10_codes: Sequence[str],
    hcpcs_codes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Audit a single claim's ICD-10-CM and HCPCS codes against FY 2027 clinical rules.

    Checks:
    - `UNKNOWN_CODE` (ERROR): code missing from active rules/billing tables.
    - `DELETED_FY2027` (ERROR): code marked `DELETED` in `icd10_fy2027_changes`,
      enriched with deterministic `suggested_replacements`.
    - `NON_BILLABLE_HEADER` (ERROR): active ICD-10 category/header with `is_billable=0`.
    - `EXCLUDES1_CONFLICT` (ERROR): two ICD-10 codes on the same claim are mutually
      exclusive according to parsed `excludes1` notes.
    - `CODE_FIRST_VIOLATION` (ERROR): active ICD-10 manifestation/secondary code with
      parseable `code_first` target patterns placed at index 0 or without a required
      underlying etiology code earlier on the claim (emits `CODE_FIRST_NOTE` `INFO`
      for prose-only `code_first` notes without explicit code patterns).
    - `USE_ADDITIONAL_CODE_MISSING` (WARNING): active ICD-10 code has parseable
      `use_additional_code` target patterns and none appear elsewhere on the claim.
    - `EXCLUDES2_NOTE` (INFO): two ICD-10 codes match an `excludes2` relationship.
    - `DUPLICATE_CODE` (WARNING): duplicate normalized ICD-10 or HCPCS code submitted.
    """
    raw_icd_list = [c for c in icd10_codes if c is not None and str(c).strip()]
    raw_hcpcs_list = [c for c in (hcpcs_codes or []) if c is not None and str(c).strip()]

    ordered_icd_nodots = [normalize_code_nodot(c) for c in raw_icd_list]
    icd_nodots = sorted({n for n in ordered_icd_nodots if n})
    norm_hcpcs_set = sorted(
        {normalize_hcpcs_code(c) for c in raw_hcpcs_list if normalize_hcpcs_code(c)}
    )

    # Batch-fetch ICD-10 FY 2027 rules (including code_first and use_additional_code).
    rules_by_nodot: dict[str, sqlite3.Row] = {}
    if icd_nodots:
        placeholders = ", ".join("?" for _ in icd_nodots)
        for row in conn.execute(
            "SELECT code, code_nodot, is_billable, short_description, long_description, "  # noqa: S608
            "excludes1, excludes2, code_first, use_additional_code "
            "FROM icd10_fy2027_rules "
            f"WHERE code_nodot IN ({placeholders})",
            icd_nodots,
        ).fetchall():
            rules_by_nodot[row["code_nodot"]] = row

    # Batch-fetch FY 2027 DELETED entries (keyed by dotless code).
    deleted_by_nodot: dict[str, sqlite3.Row] = {}
    if icd_nodots:
        placeholders = ", ".join("?" for _ in icd_nodots)
        for row in conn.execute(
            "SELECT code, description, section_context "  # noqa: S608
            "FROM icd10_fy2027_changes "
            "WHERE change_type = 'DELETED' "
            f"AND REPLACE(UPPER(code), '.', '') IN ({placeholders})",
            icd_nodots,
        ).fetchall():
            deleted_by_nodot[normalize_code_nodot(row["code"])] = row

    # Batch-fetch HCPCS Level II billing codes.
    hcpcs_by_code: dict[str, sqlite3.Row] = {}
    if norm_hcpcs_set:
        placeholders = ", ".join("?" for _ in norm_hcpcs_set)
        for row in conn.execute(
            "SELECT code, description "  # noqa: S608
            "FROM hcpcs_billing "
            f"WHERE UPPER(code) IN ({placeholders})",
            norm_hcpcs_set,
        ).fetchall():
            hcpcs_by_code[row["code"].upper()] = row

    issues: list[dict[str, Any]] = []
    icd10_results: list[dict[str, Any]] = []
    result_by_nodot: dict[str, dict[str, Any]] = {}
    normalized_icd_codes: list[str] = []
    parsed_excludes1_by_nodot: dict[str, list[dict[str, str]]] = {}
    parsed_excludes2_by_nodot: dict[str, list[dict[str, str]]] = {}
    replacements_cache: dict[str, list[dict[str, Any]]] = {}

    seen_icd_nodots: set[str] = set()
    emitted_cf_nodots: set[str] = set()
    emitted_uac_nodots: set[str] = set()

    for idx, raw_code in enumerate(raw_icd_list):
        nodot = ordered_icd_nodots[idx]
        rule_row = rules_by_nodot.get(nodot)
        deleted_row = deleted_by_nodot.get(nodot)

        if rule_row is not None:
            canonical = rule_row["code"]
            is_billable = bool(rule_row["is_billable"])
            description = rule_row["long_description"] or rule_row["short_description"] or ""
            excludes1 = rule_row["excludes1"] or ""
            excludes2 = rule_row["excludes2"] or ""
            code_first = rule_row["code_first"] or ""
            use_additional_code = rule_row["use_additional_code"] or ""
            valid = True
        elif deleted_row is not None:
            canonical = deleted_row["code"]
            is_billable = False
            description = deleted_row["description"] or ""
            excludes1 = ""
            excludes2 = ""
            code_first = ""
            use_additional_code = ""
            valid = False
        else:
            canonical = normalize_icd10_code(raw_code)
            is_billable = None
            description = None
            excludes1 = ""
            excludes2 = ""
            code_first = ""
            use_additional_code = ""
            valid = False

        normalized_icd_codes.append(canonical)
        code_issues: list[dict[str, Any]] = []
        suggested: list[dict[str, Any]] = []

        # Duplicate ICD-10 check
        if nodot and nodot in seen_icd_nodots:
            dup_issue = {
                "code": canonical,
                "code_system": "ICD-10-CM",
                "rule": "DUPLICATE_CODE",
                "severity": "WARNING",
                "message": f"Duplicate ICD-10-CM code '{canonical}' submitted on the same claim.",
                "detail": None,
            }
            code_issues.append(dup_issue)
            issues.append(dup_issue)
        elif nodot:
            seen_icd_nodots.add(nodot)

        if deleted_row is not None:
            del_desc = (deleted_row["description"] or description or "").strip()
            if nodot not in replacements_cache:
                replacements_cache[nodot] = suggest_replacements(
                    conn,
                    deleted_code=canonical,
                    deleted_desc=del_desc,
                    limit=5,
                )
            suggested = replacements_cache[nodot]
            msg = f"{canonical} was deleted in FY 2027"
            if del_desc:
                msg += f": {del_desc}."
            else:
                msg += "."
            if suggested:
                top_codes = ", ".join(r["code"] for r in suggested[:3])
                msg += f" Suggested FY 2027 replacements: {top_codes}."
            issue = {
                "code": canonical,
                "code_system": "ICD-10-CM",
                "rule": "DELETED_FY2027",
                "severity": "ERROR",
                "message": msg,
                "detail": del_desc or None,
                "suggested_replacements": suggested,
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

        # Code First sequencing & Use Additional Code checks for active ICD-10 rules
        if rule_row is not None and deleted_row is None:
            cf_clean = code_first.strip()
            if cf_clean and nodot not in emitted_cf_nodots:
                cf_patterns = parse_rule_code_patterns(cf_clean)
                if not cf_patterns:
                    emitted_cf_nodots.add(nodot)
                    cf_note = {
                        "code": canonical,
                        "code_system": "ICD-10-CM",
                        "rule": "CODE_FIRST_NOTE",
                        "severity": "INFO",
                        "message": (
                            f"Code First note for {canonical}: sequence underlying "
                            f"condition first when applicable ({cf_clean})."
                        ),
                        "detail": cf_clean,
                    }
                    code_issues.append(cf_note)
                    issues.append(cf_note)
                else:
                    earlier_nodots = [n for n in ordered_icd_nodots[:idx] if n and n != nodot]
                    has_earlier_etiology = any(
                        _pattern_matches_nodot(pat, prev_nodot)
                        for pat in cf_patterns
                        for prev_nodot in earlier_nodots
                    )
                    is_conditional = bool(_CONDITIONAL_CODE_FIRST_RE.search(cf_clean))
                    later_nodots = [n for n in ordered_icd_nodots[idx + 1 :] if n and n != nodot]
                    has_later_etiology = any(
                        _pattern_matches_nodot(pat, next_nodot)
                        for pat in cf_patterns
                        for next_nodot in later_nodots
                    )

                    if not has_earlier_etiology and (not is_conditional or has_later_etiology):
                        emitted_cf_nodots.add(nodot)
                        target_preview = ", ".join(dict.fromkeys(p["raw"] for p in cf_patterns[:5]))
                        reason_clause = (
                            "cannot be sequenced as primary diagnosis"
                            if idx == 0
                            else "is missing a required underlying etiology code sequenced earlier"
                        )
                        cf_err = {
                            "code": canonical,
                            "code_system": "ICD-10-CM",
                            "rule": "CODE_FIRST_VIOLATION",
                            "severity": "ERROR",
                            "message": (
                                f"Code First sequencing violation: {canonical} {reason_clause}; "
                                f"code first ({target_preview})."
                            ),
                            "detail": cf_clean,
                        }
                        code_issues.append(cf_err)
                        issues.append(cf_err)

            uac_clean = use_additional_code.strip()
            if uac_clean and nodot not in emitted_uac_nodots:
                uac_patterns = parse_rule_code_patterns(uac_clean)
                if uac_patterns:
                    other_nodots = [
                        n for j, n in enumerate(ordered_icd_nodots) if j != idx and n and n != nodot
                    ]
                    has_additional = any(
                        _pattern_matches_nodot(pat, other_nodot)
                        for pat in uac_patterns
                        for other_nodot in other_nodots
                    )
                    if not has_additional:
                        emitted_uac_nodots.add(nodot)
                        target_preview = ", ".join(
                            dict.fromkeys(p["raw"] for p in uac_patterns[:5])
                        )
                        uac_warn = {
                            "code": canonical,
                            "code_system": "ICD-10-CM",
                            "rule": "USE_ADDITIONAL_CODE_MISSING",
                            "severity": "WARNING",
                            "message": (
                                f"Use Additional Code note on {canonical}: consider reporting "
                                f"({target_preview}) if present and documented."
                            ),
                            "detail": uac_clean,
                        }
                        code_issues.append(uac_warn)
                        issues.append(uac_warn)

        entry = {
            "input_code": raw_code,
            "normalized_code": canonical,
            "valid": valid,
            "is_billable": is_billable,
            "deleted_fy2027": deleted_row is not None,
            "description": description,
            "excludes1": excludes1,
            "excludes2": excludes2,
            "code_first": code_first,
            "use_additional_code": use_additional_code,
            "suggested_replacements": suggested,
            "severity": _entry_severity(code_issues),
            "issues": code_issues,
        }
        icd10_results.append(entry)
        if nodot not in result_by_nodot:
            result_by_nodot[nodot] = entry
        if nodot not in parsed_excludes1_by_nodot and excludes1:
            parsed_excludes1_by_nodot[nodot] = parse_rule_code_patterns(excludes1)
        if nodot not in parsed_excludes2_by_nodot and excludes2:
            parsed_excludes2_by_nodot[nodot] = parse_rule_code_patterns(excludes2)

    # Pairwise Excludes1 conflict & Excludes2 documentation note detection.
    ordered_unique_nodots: list[str] = []
    for nodot in ordered_icd_nodots:
        if nodot and nodot not in ordered_unique_nodots:
            ordered_unique_nodots.append(nodot)

    conflicts: list[dict[str, Any]] = []
    for i, nodot_a in enumerate(ordered_unique_nodots):
        for nodot_b in ordered_unique_nodots[i + 1 :]:
            code_a = result_by_nodot[nodot_a]["normalized_code"]
            code_b = result_by_nodot[nodot_b]["normalized_code"]

            # 1. Pairwise Excludes1 (mutually exclusive -> ERROR)
            matched_e1: list[str] = []
            for pat in parsed_excludes1_by_nodot.get(nodot_a, ()):
                if _pattern_matches_nodot(pat, nodot_b):
                    desc = f"{code_a} excludes {code_b} via ({pat['raw']})"
                    if desc not in matched_e1:
                        matched_e1.append(desc)

            for pat in parsed_excludes1_by_nodot.get(nodot_b, ()):
                if _pattern_matches_nodot(pat, nodot_a):
                    desc = f"{code_b} excludes {code_a} via ({pat['raw']})"
                    if desc not in matched_e1:
                        matched_e1.append(desc)

            if matched_e1:
                conflict_msg = (
                    f"Excludes1 conflict: {code_a} and {code_b} are mutually exclusive "
                    f"({'; '.join(matched_e1)})."
                )
                conflict = {
                    "code_a": code_a,
                    "code_b": code_b,
                    "rule": "EXCLUDES1_CONFLICT",
                    "severity": "ERROR",
                    "matched_rules": matched_e1,
                    "message": conflict_msg,
                }
                conflicts.append(conflict)

                e1_issue = {
                    "code": f"{code_a} / {code_b}",
                    "code_system": "ICD-10-CM",
                    "rule": "EXCLUDES1_CONFLICT",
                    "severity": "ERROR",
                    "message": conflict_msg,
                    "detail": "; ".join(matched_e1),
                }
                issues.append(e1_issue)

                for entry in icd10_results:
                    if normalize_code_nodot(entry["normalized_code"]) in (nodot_a, nodot_b):
                        entry["issues"].append(e1_issue)
                        entry["severity"] = _entry_severity(entry["issues"])

            # 2. Pairwise Excludes2 (distinct condition documentation note -> INFO)
            matched_e2: list[str] = []
            for pat in parsed_excludes2_by_nodot.get(nodot_a, ()):
                if _pattern_matches_nodot(pat, nodot_b):
                    desc = f"{code_a} Excludes2 {code_b} via ({pat['raw']})"
                    if desc not in matched_e2:
                        matched_e2.append(desc)

            for pat in parsed_excludes2_by_nodot.get(nodot_b, ()):
                if _pattern_matches_nodot(pat, nodot_a):
                    desc = f"{code_b} Excludes2 {code_a} via ({pat['raw']})"
                    if desc not in matched_e2:
                        matched_e2.append(desc)

            if matched_e2:
                e2_msg = (
                    f"Excludes2 note: {code_a} and {code_b} represent distinct conditions "
                    f"({'; '.join(matched_e2)}); both may be billed together only when "
                    "clinical documentation supports both conditions."
                )
                e2_issue = {
                    "code": f"{code_a} / {code_b}",
                    "code_system": "ICD-10-CM",
                    "rule": "EXCLUDES2_NOTE",
                    "severity": "INFO",
                    "message": e2_msg,
                    "detail": "; ".join(matched_e2),
                }
                issues.append(e2_issue)

                for entry in icd10_results:
                    if normalize_code_nodot(entry["normalized_code"]) in (nodot_a, nodot_b):
                        entry["issues"].append(e2_issue)
                        entry["severity"] = _entry_severity(entry["issues"])

    # Scrub HCPCS Level II codes (including duplicate detection).
    hcpcs_results: list[dict[str, Any]] = []
    normalized_hcpcs_codes: list[str] = []
    seen_hcpcs: set[str] = set()

    for raw_code in raw_hcpcs_list:
        norm = normalize_hcpcs_code(raw_code)
        normalized_hcpcs_codes.append(norm)
        hrow = hcpcs_by_code.get(norm)
        h_issues: list[dict[str, Any]] = []

        if norm in seen_hcpcs:
            dup_h_issue = {
                "code": norm,
                "code_system": "HCPCS",
                "rule": "DUPLICATE_CODE",
                "severity": "WARNING",
                "message": f"Duplicate HCPCS code '{norm}' submitted on the same claim.",
                "detail": None,
            }
            h_issues.append(dup_h_issue)
            issues.append(dup_h_issue)
        elif norm:
            seen_hcpcs.add(norm)

        if hrow is not None:
            hcpcs_results.append(
                {
                    "input_code": raw_code,
                    "normalized_code": hrow["code"],
                    "valid": True,
                    "description": hrow["description"] or "",
                    "severity": _entry_severity(h_issues),
                    "issues": h_issues,
                }
            )
        else:
            unk_issue = {
                "code": norm,
                "code_system": "HCPCS",
                "rule": "UNKNOWN_CODE",
                "severity": "ERROR",
                "message": f"HCPCS code '{norm}' was not found in hcpcs_billing.",
                "detail": None,
            }
            h_issues.append(unk_issue)
            issues.append(unk_issue)
            hcpcs_results.append(
                {
                    "input_code": raw_code,
                    "normalized_code": norm,
                    "valid": False,
                    "description": None,
                    "severity": _entry_severity(h_issues),
                    "issues": h_issues,
                }
            )

    error_count = sum(1 for item in issues if item["severity"] == "ERROR")
    warning_count = sum(1 for item in issues if item["severity"] == "WARNING")
    info_count = sum(1 for item in issues if item["severity"] == "INFO")
    claim_status = "FAIL" if error_count > 0 else "PASS"
    denial_risk_score, denial_risk_level = compute_denial_risk(issues)

    return {
        "claim_status": claim_status,
        "error_count": error_count,
        "warning_count": warning_count,
        "info_count": info_count,
        "denial_risk_score": denial_risk_score,
        "denial_risk_level": denial_risk_level,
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
        if item["rule"] == "DELETED_FY2027":
            repls = [r["code"] for r in item.get("suggested_replacements", [])[:3]]
            if detail and repls:
                parts.append(f"{item['rule']}:{item['code']} ({detail} -> {', '.join(repls)})")
            elif detail:
                parts.append(f"{item['rule']}:{item['code']} ({detail})")
            elif repls:
                parts.append(f"{item['rule']}:{item['code']} (-> {', '.join(repls)})")
            else:
                parts.append(f"{item['rule']}:{item['code']}")
        else:
            parts.append(f"{item['rule']}:{item['code']}")
    return "; ".join(parts)


def _summarize_conflicts(report: Mapping[str, Any]) -> str:
    """Format pairwise Excludes1 conflicts for CSV output."""
    conflicts = report.get("conflicts", [])
    if not conflicts:
        return ""
    return "; ".join(f"{c['code_a']} vs {c['code_b']} (Excludes1)" for c in conflicts)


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
        out_row["warning_count"] = report["warning_count"]
        out_row["denial_risk_score"] = report["denial_risk_score"]
        out_row["denial_risk_level"] = report["denial_risk_level"]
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
            raise ValueError(f"Input CSV '{in_path}' must include an 'icd10_codes' header column.")
        fieldnames = get_scrubbed_csv_fieldnames(reader.fieldnames)
        audited_rows = scrub_csv_rows(conn, reader)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(audited_rows)

    return audited_rows
