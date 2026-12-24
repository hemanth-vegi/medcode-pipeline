"""CLI entry point for the medcode-pipeline harvester."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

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
        "--force-download",
        action="store_true",
        help="Re-download cached CDC FY 2027 ZIP archives.",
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

    logger.info("Initializing SQLite database at %s", args.db_path)
    conn = get_connection(args.db_path)
    try:
        init_db(conn)
        if args.build_index and not args.sync_fy2027:
            indexed = rebuild_fy2027_fts_index(conn)
            logger.info("Rebuilt SQLite FTS5 index (%d rows).", indexed)
            return 0

        harvester = MedCodeHarvester()
        harvester.run(
            conn,
            icd_terms=args.icd_terms,
            hcpcs_terms=args.hcpcs_terms,
            term_queries=args.term_queries,
            max_list=args.max_list,
        )

        if args.sync_fy2027:
            sync_fy2027(conn, force_download=args.force_download)

        harvester.backfill_missing_icd10_codes(conn)

        counts = get_table_counts(conn)
        logger.info("SQLite final row counts: %s", counts)

        include_fy2027 = bool(
            args.sync_fy2027
            or counts["icd10_fy2027_rules"] > 0
            or counts["icd10_fy2027_changes"] > 0
        )
        exports = export_all_csvs(
            conn,
            output_dir=args.output_dir,
            include_fy2027=include_fy2027,
            specialty_prefixes=args.specialty_prefix,
        )
        for name, (path, row_count) in exports.items():
            logger.info("Exported %s (%d rows) -> %s", name, row_count, path)
    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
