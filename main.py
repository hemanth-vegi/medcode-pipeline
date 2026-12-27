"""CLI entry point for the medcode-pipeline harvester."""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from pathlib import Path

from scraper.atomic_sync import rollback_database, run_atomic_sync
from scraper.cdc_fy2027 import sync_fy2027
from scraper.config import (
    DATA_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_HCPCS_SEEDS,
    DEFAULT_ICD10_SEEDS,
    DEFAULT_TERMINOLOGY_SEEDS,
)
from scraper.db import (
    export_all_csvs,
    get_connection,
    get_table_counts,
    init_db,
    rebuild_fy2027_fts_index,
)
from scraper.harvester import MedCodeHarvester
from scraper.hcpcs_bulk import sync_hcpcs
from scraper.quality import format_health_report_summary, run_health_check
from scraper.scrubber import scrub_csv_file

logger = logging.getLogger("medcode_pipeline")


def _configure_stdio_utf8() -> None:
    """Avoid cp1252 console encoding failures on Windows PowerShell."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Harvest verified public ICD-10-CM, HCPCS Level II, medical "
            "terminology, and official CDC FY 2027 ICD-10-CM rules/changes."
        )
    )
    parser.add_argument(
        "--icd-terms",
        nargs="+",
        default=list(DEFAULT_ICD10_SEEDS),
        help="ICD-10-CM search terms or code prefixes.",
    )
    parser.add_argument(
        "--hcpcs-terms",
        nargs="+",
        default=list(DEFAULT_HCPCS_SEEDS),
        help="HCPCS Level II search terms.",
    )
    parser.add_argument(
        "--term-queries",
        nargs="+",
        default=list(DEFAULT_TERMINOLOGY_SEEDS),
        help="Medical terminology / condition search queries.",
    )
    parser.add_argument(
        "--max-list",
        type=int,
        default=None,
        help=(
            "Override maxList for all endpoints (defaults: 100 for ICD-10-CM "
            "and HCPCS, 50 for Conditions)."
        ),
    )
    parser.add_argument(
        "--sync-fy2027",
        action="store_true",
        help=(
            "Download/cache official CDC FY 2027 ICD-10-CM archives, parse "
            "code descriptions, rules, and addenda, and export FY 2027 CSVs."
        ),
    )
    parser.add_argument(
        "--sync-terminology",
        action="store_true",
        help=(
            "Harvest 100%% of NLM Medical Terminology via pagination, run "
            "crosswalk backfill, and export updated CSVs."
        ),
    )
    parser.add_argument(
        "--sync-hcpcs",
        action="store_true",
        help=(
            "Harvest the full HCPCS Level II catalog (CMS bulk ZIP primary, "
            "NLM A-V API pagination fallback) and export hcpcs_billing.csv."
        ),
    )
    parser.add_argument(
        "--health-check",
        action="store_true",
        help=(
            "Run the automated Data Health & Quality Gate, write "
            "health_report.json, and print a summary report."
        ),
    )
    parser.add_argument(
        "--sync-all",
        action="store_true",
        help=(
            "Run FY 2027 sync + full terminology + full HCPCS + CSV exports + Data Health Check."
        ),
    )
    parser.add_argument(
        "--atomic-sync",
        action="store_true",
        help=(
            "Build a staging SQLite DB, enforce the Data Quality Gate, atomically swap "
            "into the live DB with .bak backup, export CSVs, and write sync_metadata.json."
        ),
    )
    parser.add_argument(
        "--min-health-score",
        type=float,
        default=100.0,
        help="Minimum health score (0-100) required for --atomic-sync to swap (default: 100.0).",
    )
    parser.add_argument(
        "--max-row-drop-pct",
        type=float,
        default=5.0,
        help=(
            "Maximum allowed percentage row drop vs. previous live DB before --atomic-sync "
            "aborts (default: 5.0)."
        ),
    )
    parser.add_argument(
        "--rollback-db",
        action="store_true",
        help="Atomically restore the previous backup database (<db_path>.bak).",
    )
    parser.add_argument(
        "--force-download",
        action="store_true",
        help="Re-download cached CDC FY 2027 and CMS HCPCS ZIP archives.",
    )
    parser.add_argument(
        "--build-index",
        action="store_true",
        help=(
            "Rebuild SQLite B-tree and FTS5 search indexes on the existing "
            "database without running network harvesters."
        ),
    )
    parser.add_argument(
        "--specialty-prefix",
        nargs="+",
        default=None,
        help=(
            "Optional ICD-10-CM code prefixes (e.g., B20 Z20 M67) to export "
            "a focused client_specialty_pitch.csv."
        ),
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"SQLite output database path (default: {DEFAULT_DB_PATH}).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DATA_DIR,
        help=f"Directory for exported CSV files (default: {DATA_DIR}).",
    )
    parser.add_argument(
        "--scrub-csv",
        type=Path,
        default=None,
        help=(
            "Audit a batch claims CSV (columns: claim_id, icd10_codes, "
            "optional hcpcs_codes) against FY 2027 rules and HCPCS billing."
        ),
    )
    parser.add_argument(
        "--scrub-out",
        type=Path,
        default=None,
        help="Output path for the audited claims CSV produced by --scrub-csv.",
    )
    parser.add_argument(
        "--eval",
        action="store_true",
        help=(
            "Run the Stage 5 quantitative evaluation benchmark (Baseline FTS5 vs. "
            "3-Signal Hybrid RRF + 10 clinical claim cases) against --db-path."
        ),
    )
    parser.add_argument(
        "--eval-out",
        type=Path,
        default=None,
        help="Optional JSON output path for the --eval benchmark report.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the harvesting, optional CDC FY 2027 sync, backfill, and CSV exports."""
    _configure_stdio_utf8()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.max_list is not None and args.max_list < 1:
        parser.error("--max-list must be a positive integer.")
    if not (0.0 <= args.min_health_score <= 100.0):
        parser.error("--min-health-score must be between 0.0 and 100.0.")
    if not (0.0 <= args.max_row_drop_pct <= 100.0):
        parser.error("--max-row-drop-pct must be between 0.0 and 100.0.")
    if args.atomic_sync and args.rollback_db:
        parser.error("--atomic-sync and --rollback-db cannot be used together.")

    if args.eval:
        from eval.benchmark import format_benchmark_report, run_evaluation_benchmark

        if not args.db_path.exists():
            logger.error("Evaluation database not found at %s", args.db_path)
            return 1
        eval_conn = sqlite3.connect(f"file:{args.db_path.as_posix()}?mode=ro", uri=True)
        eval_conn.row_factory = sqlite3.Row
        try:
            report = run_evaluation_benchmark(
                eval_conn,
                output_json_path=args.eval_out,
                enforce_assertions=True,
            )
            print(format_benchmark_report(report))
        except AssertionError as exc:
            logger.error("Evaluation benchmark assertion failed: %s", exc)
            return 1
        finally:
            eval_conn.close()
        return 0

    if args.rollback_db:
        try:
            result = rollback_database(db_path=args.db_path, output_dir=args.output_dir)
        except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
            logger.error("Rollback failed: %s", exc)
            return 1
        logger.info(
            "Rollback complete: status=%s, health_score=%.2f, duration=%.3fs",
            result["status"],
            result["health_score"],
            result["duration_seconds"],
        )
        return 0

    if args.atomic_sync:
        result = run_atomic_sync(
            db_path=args.db_path,
            output_dir=args.output_dir,
            min_health_score=args.min_health_score,
            max_row_drop_pct=args.max_row_drop_pct,
            force_download=bool(args.force_download),
            export_csvs=True,
            specialty_prefixes=args.specialty_prefix,
        )
        if result["status"] != "success":
            logger.error("Atomic sync aborted: %s", result.get("reason"))
            return 1
        logger.info(
            "Atomic sync complete: health_score=%.2f, duration=%.3fs, table_counts=%s",
            result["health_score"],
            result["duration_seconds"],
            result["table_counts"],
        )
        return 0

    logger.info("Initializing SQLite database at %s", args.db_path)
    conn = get_connection(args.db_path)
    try:
        init_db(conn)
        run_fy2027 = bool(args.sync_fy2027 or args.sync_all)
        run_term = bool(args.sync_terminology or args.sync_all)
        run_hcpcs = bool(args.sync_hcpcs or args.sync_all)
        run_quality = bool(args.health_check or args.sync_all)
        run_scrub = args.scrub_csv is not None
        has_targeted_mode = bool(
            run_fy2027 or run_term or run_hcpcs or run_quality or args.build_index or run_scrub
        )

        if run_scrub:
            if not args.scrub_csv.exists():
                raise FileNotFoundError(f"Claims CSV not found: {args.scrub_csv}")
            out_path = args.scrub_out or args.scrub_csv.with_name(
                f"{args.scrub_csv.stem}_scrubbed.csv"
            )
            audited = scrub_csv_file(conn, args.scrub_csv, out_path)
            passed = sum(1 for r in audited if r["claim_status"] == "PASS")
            failed = len(audited) - passed
            logger.info(
                "Scrubbed %d claims (%d PASS, %d FAIL) -> %s",
                len(audited),
                passed,
                failed,
                out_path,
            )
            if not (run_fy2027 or run_term or run_hcpcs or run_quality or args.build_index):
                return 0

        if args.build_index and not (run_fy2027 or run_term or run_hcpcs or run_quality):
            indexed = rebuild_fy2027_fts_index(conn)
            logger.info("Rebuilt SQLite FTS5 index (%d rows).", indexed)
            return 0

        harvester = MedCodeHarvester()

        # Default Phase 1 seed harvest runs when no targeted Sprint 1 mode is requested.
        if not has_targeted_mode or (args.sync_fy2027 and not args.sync_all):
            harvester.run(
                conn,
                icd_terms=args.icd_terms,
                hcpcs_terms=args.hcpcs_terms,
                term_queries=args.term_queries,
                max_list=args.max_list,
            )

        if run_fy2027:
            sync_fy2027(conn, force_download=args.force_download)

        if run_term:
            harvester.harvest_all_terminology(conn)
            harvester.backfill_missing_icd10_codes(conn)
        elif not has_targeted_mode or (args.sync_fy2027 and not args.sync_all):
            harvester.backfill_missing_icd10_codes(conn)

        if run_hcpcs:
            hcpcs_result = sync_hcpcs(conn, force_download=args.force_download)
            logger.info(
                "HCPCS sync result: source=%s, parsed=%d, upserted=%d (%s)",
                hcpcs_result["source"],
                hcpcs_result["records_parsed"],
                hcpcs_result["upserted"],
                hcpcs_result["detail"],
            )

        counts = get_table_counts(conn)
        logger.info("SQLite final row counts: %s", counts)

        if not has_targeted_mode or run_fy2027 or run_term or run_hcpcs:
            include_fy2027 = bool(
                run_fy2027 or counts["icd10_fy2027_rules"] > 0 or counts["icd10_fy2027_changes"] > 0
            )
            exports = export_all_csvs(
                conn,
                output_dir=args.output_dir,
                include_fy2027=include_fy2027,
                specialty_prefixes=args.specialty_prefix,
            )
            for name, (path, row_count) in exports.items():
                logger.info("Exported %s (%d rows) -> %s", name, row_count, path)

        if run_quality:
            report_path = args.output_dir / "health_report.json"
            report = run_health_check(conn, output_path=report_path)
            logger.info("Wrote data health report -> %s", report_path)
            print(format_health_report_summary(report))
    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
