"""Deterministic Model Context Protocol (MCP) server for medcode-pipeline.

Wraps the FY 2027 ICD-10-CM rules, HCPCS Level II catalog, pairwise Excludes1
claim scrubber, FY 2027 addenda changes, and dataset health metadata behind
strictly read-only SQLite access.

CRITICAL stdio transport rule: never write to stdout in this module. All logs
go strictly to stderr so stdout remains reserved for JSON-RPC frames.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

from scraper.config import DEFAULT_DB_PATH
from scraper.db import (
    get_table_counts,
    lookup_hcpcs_code,
    lookup_icd10_code,
    normalize_code_nodot,
    query_fy2027_changes,
    search_icd10_fts,
)
from scraper.db import (
    search_hcpcs as db_search_hcpcs,
)
from scraper.hybrid_search import (
    hybrid_search_icd10 as run_hybrid_search_icd10,
)
from scraper.scrubber import (
    normalize_icd10_code,
)
from scraper.scrubber import (
    scrub_claim as run_claim_scrubber,
)

_logger = logging.getLogger("medcode.mcp")
_VALID_CHANGE_TYPES = frozenset({"ADDED", "DELETED", "REVISED"})

mcp = MCPServer(
    "medcode-pipeline",
    instructions=(
        "Deterministic FY 2027 ICD-10-CM and HCPCS Level II validation, FTS5 search, "
        "pairwise Excludes1 claim scrubbing, and dataset health guardrails. "
        "All queries execute read-only against the local SQLite database."
    ),
    log_level=None,
)


def _configure_stderr_logging() -> None:
    """Ensure MCP server logs go strictly to stderr, never stdout."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
    _logger.handlers = [handler]
    _logger.setLevel(logging.INFO)
    _logger.propagate = False


def get_db_path() -> Path:
    """Resolve the active SQLite database path from `MEDCODE_DB_PATH`."""
    return Path(os.environ.get("MEDCODE_DB_PATH", str(DEFAULT_DB_PATH)))


def _open_readonly_db() -> sqlite3.Connection:
    """Open the SQLite database strictly read-only (`mode=ro`) without creating files."""
    db_path = get_db_path()
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite database not found at {db_path}.")
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _clamp_limit(limit: int, *, minimum: int = 1, maximum: int = 50) -> int:
    """Clamp user-supplied integer limits to a safe inclusive range."""
    return max(minimum, min(int(limit), maximum))


def _read_json_file(path: Path) -> dict[str, Any] | None:
    """Safely read a JSON object file, returning None if absent or invalid."""
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        _logger.debug("Unable to read metadata file %s: %s", path, exc)
        return None
    return payload if isinstance(payload, dict) else None


def _build_dataset_health() -> dict[str, Any]:
    """Assemble live table counts alongside health_report.json and sync_metadata.json."""
    db_path = get_db_path()
    report_path = db_path.parent / "health_report.json"
    sync_path = db_path.parent / "sync_metadata.json"

    db_exists = db_path.exists()
    table_counts: dict[str, int] = {}
    status = "ok" if db_exists else "degraded"
    db_error: str | None = None

    if db_exists:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            table_counts = get_table_counts(conn)
        except sqlite3.Error as exc:
            status = "degraded"
            db_error = str(exc)
        finally:
            if conn is not None:
                conn.close()

    raw_report = _read_json_file(report_path)
    if raw_report is not None:
        health_report: dict[str, Any] = {
            "available": True,
            "status": raw_report.get("status"),
            "health_score": raw_report.get("health_score"),
            "generated_at": raw_report.get("generated_at"),
        }
    else:
        health_report = {
            "available": False,
            "status": None,
            "health_score": None,
            "generated_at": None,
        }

    raw_sync = _read_json_file(sync_path)
    if raw_sync is not None:
        sync_metadata: dict[str, Any] = {
            "available": True,
            "status": raw_sync.get("status"),
            "started_at": raw_sync.get("started_at"),
            "finished_at": raw_sync.get("finished_at"),
            "duration_seconds": raw_sync.get("duration_seconds"),
            "health_score": raw_sync.get("health_score"),
            "row_deltas": raw_sync.get("row_deltas"),
            "rollback_available": raw_sync.get("rollback_available"),
            "rolled_back": raw_sync.get("rolled_back"),
        }
    else:
        sync_metadata = {
            "available": False,
            "status": None,
            "started_at": None,
            "finished_at": None,
            "duration_seconds": None,
            "health_score": None,
            "row_deltas": None,
            "rollback_available": None,
            "rolled_back": None,
        }

    result: dict[str, Any] = {
        "status": status,
        "db_path": str(db_path),
        "db_exists": db_exists,
        "table_counts": table_counts,
        "health_report": health_report,
        "sync_metadata": sync_metadata,
    }
    if db_error is not None:
        result["error"] = db_error
    return result


def _lookup_icd10_payload(code: str) -> dict[str, Any]:
    """Shared read-only ICD-10-CM FY 2027 lookup payload for tool and resource."""
    conn = _open_readonly_db()
    try:
        record = lookup_icd10_code(conn, code)
    finally:
        conn.close()

    if record is None:
        return {
            "found": False,
            "code": normalize_icd10_code(code) or code.strip(),
            "error": f"ICD-10-CM code '{code}' was not found in active FY 2027 rules.",
        }

    return {
        "found": True,
        "code": record["code"],
        "code_nodot": record["code_nodot"],
        "billable": record["is_billable"],
        "short_desc": record["short_description"],
        "long_desc": record["long_description"],
        "chapter_desc": record["chapter_desc"],
        "includes": record["includes"],
        "inclusion_terms": record["inclusion_terms"],
        "excludes1": record["excludes1"],
        "excludes2": record["excludes2"],
        "code_first": record["code_first"],
        "use_additional_code": record["use_additional_code"],
        "fy2027_changes": record["fy2027_changes"],
    }


@mcp.tool()
def lookup_icd10(code: str) -> dict[str, Any]:
    """Look up full FY 2027 ICD-10-CM clinical rules for a dotted or dotless code."""
    return _lookup_icd10_payload(code)


@mcp.tool()
def search_icd10(
    query: str,
    billable_only: bool = False,
    limit: int = 10,
) -> dict[str, Any]:
    """Search 98k+ FY 2027 ICD-10-CM rules via SQLite FTS5 BM25 ranking."""
    clamped_limit = _clamp_limit(limit, minimum=1, maximum=50)
    conn = _open_readonly_db()
    try:
        total, rows = search_icd10_fts(
            conn,
            query=query,
            billable_only=billable_only,
            limit=clamped_limit,
            offset=0,
        )
    finally:
        conn.close()

    results = [
        {
            "code": row["code"],
            "code_nodot": row["code_nodot"],
            "billable": row["is_billable"],
            "short_desc": row["short_description"],
            "long_desc": row["long_description"],
            "chapter_desc": row["chapter_desc"],
            "excludes1": row["excludes1"],
            "excludes2": row["excludes2"],
        }
        for row in rows
    ]
    return {
        "query": query,
        "billable_only": billable_only,
        "limit": clamped_limit,
        "total": total,
        "returned": len(results),
        "results": results,
    }


@mcp.tool()
def hybrid_search_icd10(
    query: str,
    billable_only: bool = False,
    limit: int = 10,
) -> dict[str, Any]:
    """3-signal Hybrid Clinical Search (FTS5 BM25 + Terminology Bridge + Trigram Typo RRF)."""
    clamped_limit = _clamp_limit(limit, minimum=1, maximum=50)
    conn = _open_readonly_db()
    try:
        payload = run_hybrid_search_icd10(
            conn,
            query=query,
            billable_only=billable_only,
            limit=clamped_limit,
        )
    finally:
        conn.close()

    return {
        "query": payload["query"],
        "normalized_query": payload["normalized_query"],
        "corrected_terms": payload["corrected_terms"],
        "expanded_terms": payload["expanded_terms"],
        "billable_only": payload["billable_only"],
        "limit": clamped_limit,
        "total": payload["total"],
        "returned": len(payload["items"]),
        "latency_ms": payload["latency_ms"],
        "items": payload["items"],
    }


@mcp.tool()
def scrub_claim(
    icd10_codes: list[str],
    hcpcs_codes: list[str] | None = None,
) -> dict[str, Any]:
    """Audit ICD-10-CM and HCPCS codes for errors, FY 2027 deletions, and Excludes1 conflicts."""
    conn = _open_readonly_db()
    try:
        return run_claim_scrubber(conn, icd10_codes=icd10_codes, hcpcs_codes=hcpcs_codes)
    finally:
        conn.close()


@mcp.tool()
def lookup_hcpcs(code: str) -> dict[str, Any]:
    """Look up an exact HCPCS Level II billing code (case-insensitive)."""
    conn = _open_readonly_db()
    try:
        record = lookup_hcpcs_code(conn, code)
    finally:
        conn.close()

    if record is None:
        return {
            "found": False,
            "code": code.strip().upper(),
            "error": f"HCPCS code '{code}' was not found in hcpcs_billing.",
        }

    return {
        "found": True,
        "code": record["code"],
        "description": record["description"],
        "fetched_at": record["fetched_at"],
    }


@mcp.tool()
def search_hcpcs(query: str, limit: int = 10) -> dict[str, Any]:
    """Search HCPCS Level II billing codes by code prefix or description keyword."""
    clamped_limit = _clamp_limit(limit, minimum=1, maximum=50)
    conn = _open_readonly_db()
    try:
        total, rows = db_search_hcpcs(conn, query=query, limit=clamped_limit, offset=0)
    finally:
        conn.close()

    return {
        "query": query,
        "limit": clamped_limit,
        "total": total,
        "returned": len(rows),
        "results": rows,
    }


@mcp.tool()
def search_fy2027_changes(
    change_type: str | None = None,
    query: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Filter official CDC FY 2027 ADDED, DELETED, and REVISED ICD-10-CM code changes."""
    clamped_limit = _clamp_limit(limit, minimum=1, maximum=100)
    norm_type = change_type.strip().upper() if change_type and change_type.strip() else None
    if norm_type is not None and norm_type not in _VALID_CHANGE_TYPES:
        return {
            "error": (
                f"Unsupported change_type '{change_type}'. Allowed values: ADDED, DELETED, REVISED."
            ),
            "change_type": norm_type,
            "query": query,
            "limit": clamped_limit,
            "total": 0,
            "returned": 0,
            "results": [],
        }

    cleaned_query = query.strip() if query else ""
    conn = _open_readonly_db()
    try:
        if cleaned_query:
            _, all_rows = query_fy2027_changes(
                conn,
                change_type=norm_type,
                prefix=None,
                limit=10000,
                offset=0,
            )
            q_lower = cleaned_query.lower()
            q_nodot = normalize_code_nodot(cleaned_query)
            matched = [
                row
                for row in all_rows
                if (q_nodot and q_nodot in normalize_code_nodot(row["code"]))
                or q_lower in row["code"].lower()
                or q_lower in row["description"].lower()
                or q_lower in row["section_context"].lower()
            ]
            total = len(matched)
            rows = matched[:clamped_limit]
        else:
            total, rows = query_fy2027_changes(
                conn,
                change_type=norm_type,
                prefix=None,
                limit=clamped_limit,
                offset=0,
            )
    finally:
        conn.close()

    return {
        "change_type": norm_type,
        "query": cleaned_query or None,
        "limit": clamped_limit,
        "total": total,
        "returned": len(rows),
        "results": rows,
    }


@mcp.tool()
def get_dataset_health() -> dict[str, Any]:
    """Return live SQLite table counts, health_report.json score, and sync_metadata.json status."""
    return _build_dataset_health()


@mcp.resource("medcode://health", mime_type="application/json")
def health_resource() -> str:
    """JSON summary of dataset row counts, health score, and latest sync status."""
    return json.dumps(_build_dataset_health(), indent=2)


@mcp.resource("medcode://icd10/{code}", mime_type="application/json")
def icd10_rule_resource(code: str) -> str:
    """JSON representation of the FY 2027 ICD-10-CM rule for a specific code."""
    return json.dumps(_lookup_icd10_payload(code), indent=2)


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for running the MCP server."""
    parser = argparse.ArgumentParser(
        description="Run the deterministic medcode-pipeline MCP server."
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface when using streamable-http transport (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8001,
        help="Port when using streamable-http transport (default: 8001).",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Optional override for MEDCODE_DB_PATH.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Parse CLI arguments and run the MCP server over the selected transport."""
    _configure_stderr_logging()
    args = build_arg_parser().parse_args(argv)
    if args.db_path:
        os.environ["MEDCODE_DB_PATH"] = args.db_path

    if args.transport == "streamable-http":
        _logger.info(
            "Starting medcode-pipeline MCP server over streamable-http at %s:%d",
            args.host,
            args.port,
        )
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
