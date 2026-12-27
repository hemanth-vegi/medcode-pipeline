"""Quantitative benchmark comparing Baseline FTS5 vs. 3-Signal Hybrid RRF & Rules Engine v2."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from scraper.db import normalize_code_nodot, search_icd10_fts
from scraper.hybrid_search import hybrid_search_icd10
from scraper.scrubber import scrub_claim

DEFAULT_GOLDEN_PATH = Path(__file__).resolve().parent / "golden_queries.json"
_CATEGORY_ORDER = ("exact_clinical", "lay_symptom", "typo_recovery", "fy2027_new")


def load_golden_dataset(golden_path: Path | str = DEFAULT_GOLDEN_PATH) -> dict[str, Any]:
    """Load the golden queries and clinical claim cases from JSON."""
    path = Path(golden_path)
    return json.loads(path.read_text(encoding="utf-8"))


def _is_relevant_code(code: str, expected_prefixes: Sequence[str]) -> bool:
    """Return True if `code` matches any expected prefix (normalized dotless)."""
    code_nd = normalize_code_nodot(code)
    if not code_nd:
        return False
    return any(
        code_nd.startswith(normalize_code_nodot(pref))
        for pref in expected_prefixes
        if normalize_code_nodot(pref)
    )


def _compute_query_ir_metrics(
    codes: Sequence[str],
    expected_prefixes: Sequence[str],
    *,
    ideal_hits: int,
) -> dict[str, float]:
    """Compute binary-relevance `recall_at_5`, `mrr_at_10`, and `ndcg_at_10`."""
    top10 = list(codes[:10])
    rels = [1 if _is_relevant_code(c, expected_prefixes) else 0 for c in top10]

    recall_at_5 = 1.0 if any(rels[:5]) else 0.0

    mrr_at_10 = 0.0
    for idx, rel in enumerate(rels, start=1):
        if rel:
            mrr_at_10 = 1.0 / float(idx)
            break

    dcg = sum(float(rel) / math.log2(float(idx) + 1.0) for idx, rel in enumerate(rels, start=1))
    k_ideal = max(1, min(10, int(ideal_hits)))
    idcg = sum(1.0 / math.log2(float(idx) + 1.0) for idx in range(1, k_ideal + 1))
    ndcg_at_10 = (dcg / idcg) if idcg > 0 else 0.0

    return {
        "recall_at_5": recall_at_5,
        "mrr_at_10": mrr_at_10,
        "ndcg_at_10": min(1.0, ndcg_at_10),
    }


def _percentile(values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile (e.g., `0.50` for p50, `0.95` for p95)."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    pos = (len(ordered) - 1) * pct
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return round(ordered[low], 3)
    weight = pos - low
    return round(ordered[low] * (1.0 - weight) + ordered[high] * weight, 3)


def _aggregate_metrics(
    records: Sequence[dict[str, Any]],
    engine_key: str,
) -> dict[str, float]:
    """Aggregate mean Recall@5, MRR@10, nDCG@10, p50_ms, and p95_ms for an engine."""
    if not records:
        return {
            "count": 0,
            "recall_at_5": 0.0,
            "mrr_at_10": 0.0,
            "ndcg_at_10": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
        }
    n = float(len(records))
    latencies = [float(r[f"{engine_key}_ms"]) for r in records]
    return {
        "count": len(records),
        "recall_at_5": round(sum(r[engine_key]["recall_at_5"] for r in records) / n, 4),
        "mrr_at_10": round(sum(r[engine_key]["mrr_at_10"] for r in records) / n, 4),
        "ndcg_at_10": round(sum(r[engine_key]["ndcg_at_10"] for r in records) / n, 4),
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
    }


def _evaluate_claim_case(
    conn: sqlite3.Connection,
    case: dict[str, Any],
) -> dict[str, Any]:
    """Run `scrub_claim` on a single golden claim case and verify all rule expectations."""
    result = scrub_claim(
        conn,
        icd10_codes=case.get("icd10_codes", []),
        hcpcs_codes=case.get("hcpcs_codes", []),
    )
    detected_rules = sorted({iss["rule"] for iss in result.get("issues", [])})
    failures: list[str] = []

    expected_status = case["expected_status"]
    if result["claim_status"] != expected_status:
        failures.append(f"status {result['claim_status']} != expected {expected_status}")

    for req_rule in case.get("expected_rules", []):
        if req_rule not in detected_rules:
            failures.append(f"missing expected rule {req_rule}")

    for bad_rule in case.get("forbidden_rules", []):
        if bad_rule in detected_rules:
            failures.append(f"unexpected forbidden rule {bad_rule}")

    expected_repl_pref = case.get("expected_replacement_prefix")
    if expected_repl_pref:
        pref_nd = normalize_code_nodot(expected_repl_pref)
        del_issues = [
            iss for iss in result.get("issues", []) if iss.get("rule") == "DELETED_FY2027"
        ]
        top3_repls = [
            rep["code"] for iss in del_issues for rep in iss.get("suggested_replacements", [])[:3]
        ]
        if not any(normalize_code_nodot(c).startswith(pref_nd) for c in top3_repls):
            failures.append(
                f"expected top-3 replacement prefix {expected_repl_pref}, got {top3_repls}"
            )

    min_warnings = case.get("min_warnings")
    if min_warnings is not None and int(result["warning_count"]) < int(min_warnings):
        failures.append(f"warning_count {result['warning_count']} < {min_warnings}")

    max_risk = case.get("max_denial_risk_score")
    if max_risk is not None and int(result["denial_risk_score"]) > int(max_risk):
        failures.append(f"denial_risk_score {result['denial_risk_score']} > {max_risk}")

    return {
        "id": case["id"],
        "description": case["description"],
        "passed": len(failures) == 0,
        "claim_status": result["claim_status"],
        "denial_risk_score": result["denial_risk_score"],
        "denial_risk_level": result["denial_risk_level"],
        "detected_rules": detected_rules,
        "failures": failures,
    }


def run_evaluation_benchmark(
    conn: sqlite3.Connection,
    *,
    golden_path: Path | str = DEFAULT_GOLDEN_PATH,
    output_json_path: Path | str | None = None,
    enforce_assertions: bool = True,
) -> dict[str, Any]:
    """Run Baseline FTS5 vs. Hybrid RRF search evaluation and 10-case clinical rules audit."""
    dataset = load_golden_dataset(golden_path)
    queries: list[dict[str, Any]] = dataset["queries"]
    claims: list[dict[str, Any]] = dataset["claims"]

    # Warmup pass (primes SQLite page cache and lazy trigram vocabulary index).
    for q_case in queries:
        q_text = q_case["query"]
        search_icd10_fts(conn, query=q_text, billable_only=False, limit=10, offset=0)
        hybrid_search_icd10(conn, query=q_text, billable_only=False, limit=10)

    # Timed evaluation pass (3 iterations taking median latency per query for low jitter).
    query_records: list[dict[str, Any]] = []
    for q_case in queries:
        q_text = q_case["query"]
        expected_prefixes = q_case["expected_prefixes"]

        fts_times: list[float] = []
        fts_rows: list[dict[str, Any]] = []
        for _ in range(3):
            t0 = time.perf_counter()
            _, fts_rows = search_icd10_fts(
                conn,
                query=q_text,
                billable_only=False,
                limit=10,
                offset=0,
            )
            fts_times.append((time.perf_counter() - t0) * 1000.0)

        hyb_times: list[float] = []
        hyb_resp: dict[str, Any] = {}
        for _ in range(3):
            t0 = time.perf_counter()
            hyb_resp = hybrid_search_icd10(
                conn,
                query=q_text,
                billable_only=False,
                limit=10,
            )
            hyb_times.append((time.perf_counter() - t0) * 1000.0)

        fts_codes = [r["code"] for r in fts_rows]
        hyb_codes = [item["code"] for item in hyb_resp.get("items", [])]

        # Shared per-query IDCG pool so Baseline FTS5 and Hybrid RRF use identical denominators.
        relevant_union = {
            normalize_code_nodot(c)
            for c in (*fts_codes[:10], *hyb_codes[:10])
            if _is_relevant_code(c, expected_prefixes)
        }
        ideal_hits = max(1, min(10, len(relevant_union)))

        fts_ir = _compute_query_ir_metrics(fts_codes, expected_prefixes, ideal_hits=ideal_hits)
        hyb_ir = _compute_query_ir_metrics(hyb_codes, expected_prefixes, ideal_hits=ideal_hits)

        query_records.append(
            {
                "id": q_case["id"],
                "category": q_case["category"],
                "query": q_text,
                "expected_prefixes": expected_prefixes,
                "fts5_top5": fts_codes[:5],
                "hybrid_top5": hyb_codes[:5],
                "corrected_terms": hyb_resp.get("corrected_terms", []),
                "expanded_terms": hyb_resp.get("expanded_terms", []),
                "fts5_ms": round(sorted(fts_times)[1], 3),
                "hybrid_ms": round(sorted(hyb_times)[1], 3),
                "fts5": fts_ir,
                "hybrid": hyb_ir,
            }
        )

    overall_fts = _aggregate_metrics(query_records, "fts5")
    overall_hyb = _aggregate_metrics(query_records, "hybrid")

    by_category: dict[str, dict[str, Any]] = {}
    for cat in _CATEGORY_ORDER:
        cat_slice = [r for r in query_records if r["category"] == cat]
        if cat_slice:
            by_category[cat] = {
                "count": len(cat_slice),
                "fts5": _aggregate_metrics(cat_slice, "fts5"),
                "hybrid": _aggregate_metrics(cat_slice, "hybrid"),
            }

    claim_results = [_evaluate_claim_case(conn, case) for case in claims]
    claims_passed = sum(1 for c in claim_results if c["passed"])
    claims_total = len(claim_results)
    claims_accuracy = round((claims_passed / claims_total) if claims_total else 0.0, 4)

    report: dict[str, Any] = {
        "query_count": len(query_records),
        "overall": {
            "fts5": overall_fts,
            "hybrid": overall_hyb,
            "delta": {
                "recall_at_5": round(overall_hyb["recall_at_5"] - overall_fts["recall_at_5"], 4),
                "mrr_at_10": round(overall_hyb["mrr_at_10"] - overall_fts["mrr_at_10"], 4),
                "ndcg_at_10": round(overall_hyb["ndcg_at_10"] - overall_fts["ndcg_at_10"], 4),
            },
        },
        "by_category": by_category,
        "claims_benchmark": {
            "total": claims_total,
            "passed": claims_passed,
            "accuracy": claims_accuracy,
            "cases": claim_results,
        },
        "queries": query_records,
    }

    if output_json_path is not None:
        out_file = Path(output_json_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(json.dumps(report, indent=2), encoding="utf-8")

    if enforce_assertions:
        if overall_hyb["recall_at_5"] <= overall_fts["recall_at_5"]:
            raise AssertionError(
                f"Expected Hybrid RRF Recall@5 ({overall_hyb['recall_at_5']:.4f}) > "
                f"Baseline FTS5 ({overall_fts['recall_at_5']:.4f})."
            )
        if overall_hyb["mrr_at_10"] <= overall_fts["mrr_at_10"]:
            raise AssertionError(
                f"Expected Hybrid RRF MRR@10 ({overall_hyb['mrr_at_10']:.4f}) > "
                f"Baseline FTS5 ({overall_fts['mrr_at_10']:.4f})."
            )
        if claims_passed != claims_total:
            failed_ids = [c["id"] for c in claim_results if not c["passed"]]
            raise AssertionError(
                f"Clinical Rules Engine v2 failed {claims_total - claims_passed}/{claims_total} "
                f"benchmark claim cases: {failed_ids}"
            )

    return report


def format_benchmark_report(report: dict[str, Any]) -> str:
    """Render a clean ASCII/Markdown summary table comparing Baseline FTS5 vs. Hybrid RRF."""
    ov_fts = report["overall"]["fts5"]
    ov_hyb = report["overall"]["hybrid"]
    delta = report["overall"]["delta"]

    lines: list[str] = [
        "=" * 94,
        "medcode-pipeline Stage 5 Quantitative Benchmark — Baseline FTS5 vs. 3-Signal Hybrid RRF",
        "=" * 94,
        (
            f"{'Split':<18} | {'Engine':<12} | {'Queries':>7} | {'Recall@5':>9} | "
            f"{'MRR@10':>8} | {'nDCG@10':>8} | {'p50 (ms)':>9} | {'p95 (ms)':>9}"
        ),
        "-" * 94,
    ]

    for cat, payload in report["by_category"].items():
        cnt = payload["count"]
        c_fts = payload["fts5"]
        c_hyb = payload["hybrid"]
        lines.append(
            f"{cat:<18} | {'Baseline FTS5':<12} | {cnt:>7d} | "
            f"{c_fts['recall_at_5']:>9.4f} | {c_fts['mrr_at_10']:>8.4f} | "
            f"{c_fts['ndcg_at_10']:>8.4f} | {c_fts['p50_ms']:>9.3f} | {c_fts['p95_ms']:>9.3f}"
        )
        lines.append(
            f"{'':<18} | {'Hybrid RRF':<12} | {cnt:>7d} | "
            f"{c_hyb['recall_at_5']:>9.4f} | {c_hyb['mrr_at_10']:>8.4f} | "
            f"{c_hyb['ndcg_at_10']:>8.4f} | {c_hyb['p50_ms']:>9.3f} | {c_hyb['p95_ms']:>9.3f}"
        )
        lines.append("-" * 94)

    q_total = report["query_count"]
    lines.append(
        f"{'OVERALL':<18} | {'Baseline FTS5':<12} | {q_total:>7d} | "
        f"{ov_fts['recall_at_5']:>9.4f} | {ov_fts['mrr_at_10']:>8.4f} | "
        f"{ov_fts['ndcg_at_10']:>8.4f} | {ov_fts['p50_ms']:>9.3f} | {ov_fts['p95_ms']:>9.3f}"
    )
    lines.append(
        f"{'OVERALL':<18} | {'Hybrid RRF':<12} | {q_total:>7d} | "
        f"{ov_hyb['recall_at_5']:>9.4f} | {ov_hyb['mrr_at_10']:>8.4f} | "
        f"{ov_hyb['ndcg_at_10']:>8.4f} | {ov_hyb['p50_ms']:>9.3f} | {ov_hyb['p95_ms']:>9.3f}"
    )
    lines.append(
        f"{'GAIN (Hybrid-FTS5)':<18} | {'Delta':<12} | {q_total:>7d} | "
        f"{delta['recall_at_5']:>+9.4f} | {delta['mrr_at_10']:>+8.4f} | "
        f"{delta['ndcg_at_10']:>+8.4f} | {'—':>9} | {'—':>9}"
    )
    lines.append("=" * 94)

    cb = report["claims_benchmark"]
    lines.append(
        f"Clinical Rules Engine v2 Claim Audit Accuracy: "
        f"{cb['passed']}/{cb['total']} ({cb['accuracy'] * 100.0:.1f}%)"
    )
    for c in cb["cases"]:
        mark = "PASS" if c["passed"] else "FAIL"
        rules_str = ", ".join(c["detected_rules"]) if c["detected_rules"] else "CLEAN"
        lines.append(
            f"  [{mark}] {c['id']} -> claim_status={c['claim_status']:<4} "
            f"risk={c['denial_risk_score']:>3d}/100 ({c['denial_risk_level']:<8}) "
            f"rules=[{rules_str}]"
        )
        if c["failures"]:
            lines.append(f"         failures: {'; '.join(c['failures'])}")
    lines.append("=" * 94)
    return "\n".join(lines)
