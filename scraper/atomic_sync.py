"""Safe atomic ETL runner with automated Data Quality Gate and rollback."""

from __future__ import annotations

import inspect
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .cdc_fy2027 import sync_fy2027
from .config import DATA_DIR, DEFAULT_DB_PATH
from .db import (
    export_all_csvs,
    get_connection,
    get_table_counts,
    init_db,
    rebuild_fy2027_fts_index,
)
from .harvester import MedCodeHarvester
from .hcpcs_bulk import sync_hcpcs
from .quality import run_health_check

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write JSON atomically using a temp file in the target directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(json.dumps(payload, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Copy `src` to `dst` atomically via a temp file in `dst.parent` + os.replace."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with (
            src.open("rb") as src_fh,
            tempfile.NamedTemporaryFile(
                mode="wb",
                dir=dst.parent,
                prefix=f".{dst.name}.",
                suffix=".tmp",
                delete=False,
            ) as dst_fh,
        ):
            tmp_path = Path(dst_fh.name)
            shutil.copyfileobj(src_fh, dst_fh)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        os.replace(tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _remove_sqlite_sidecars(db_path: Path) -> None:
    """Remove orphaned SQLite WAL/SHM sidecar files if present."""
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def _finalize_sqlite_connection(conn: sqlite3.Connection) -> None:
    """Checkpoint WAL (if active), revert to DELETE journal mode, commit, and close."""
    try:
        conn.commit()
        mode_rows = conn.execute("PRAGMA journal_mode").fetchall()
        mode = str(mode_rows[0][0]).strip().lower() if mode_rows else ""
        if mode == "wal":
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        conn.execute("PRAGMA journal_mode=DELETE").fetchall()
        conn.commit()
    finally:
        conn.close()


def _snapshot_table_counts(db_path: Path) -> dict[str, int]:
    """Read row counts from an existing SQLite DB in read-only mode."""
    if not db_path.exists():
        return {}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return get_table_counts(conn)
    except sqlite3.Error as exc:
        logger.warning("Could not snapshot baseline counts from %s: %s", db_path, exc)
        return {}
    finally:
        if conn is not None:
            conn.close()


def _verify_sqlite_readable(db_path: Path) -> dict[str, int]:
    """Verify `db_path` exists, passes `PRAGMA quick_check`, and returns table counts."""
    if not db_path.exists():
        raise FileNotFoundError(f"Backup SQLite database not found: {db_path}")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        check_rows = conn.execute("PRAGMA quick_check").fetchall()
        if not check_rows or str(check_rows[0][0]).strip().lower() != "ok":
            detail = str(check_rows[0][0]) if check_rows else "empty quick_check result"
            raise ValueError(f"Backup SQLite database failed quick_check ({db_path}): {detail}")
        return get_table_counts(conn)
    except sqlite3.Error as exc:
        raise ValueError(f"Backup SQLite database is unreadable ({db_path}): {exc}") from exc
    finally:
        if conn is not None:
            conn.close()


def _invoke_sync_runner(
    sync_runner: Callable[..., Any],
    conn: sqlite3.Connection,
    force_download: bool,
) -> Any:
    """Invoke a sync callback accepting `(conn)` or `(conn, force_download)` signatures."""
    sig = inspect.signature(sync_runner)
    params = list(sig.parameters.values())
    has_var_positional = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
    has_var_keyword = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)

    if "force_download" in sig.parameters:
        return sync_runner(conn, force_download=force_download)
    if has_var_keyword:
        return sync_runner(conn, force_download=force_download)
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if has_var_positional or len(positional) >= 2:
        return sync_runner(conn, force_download)
    return sync_runner(conn)


def _compute_row_deltas(
    baseline_counts: Mapping[str, int],
    new_counts: Mapping[str, int],
) -> dict[str, int]:
    """Compute net row count deltas (`new - baseline`) for all tables."""
    all_tables = sorted(set(baseline_counts) | set(new_counts))
    return {
        table: int(new_counts.get(table, 0)) - int(baseline_counts.get(table, 0))
        for table in all_tables
    }


def _write_metadata_copies(
    metadata_path: Path,
    out_dir: Path,
    payload: Mapping[str, Any],
) -> None:
    _atomic_write_json(metadata_path, payload)
    out_metadata = out_dir / "sync_metadata.json"
    if out_metadata.resolve() != metadata_path.resolve():
        _atomic_write_json(out_metadata, payload)


def default_sync_runner(conn: sqlite3.Connection, force_download: bool = False) -> None:
    """Run the full production ETL pipeline against the supplied SQLite connection."""
    init_db(conn)
    sync_fy2027(conn, force_download=force_download)

    harvester = MedCodeHarvester()
    harvester.harvest_all_terminology(conn)
    harvester.backfill_missing_icd10_codes(conn)

    hcpcs_result = sync_hcpcs(conn, force_download=force_download)
    logger.info(
        "HCPCS sync result: source=%s, parsed=%d, upserted=%d (%s)",
        hcpcs_result["source"],
        hcpcs_result["records_parsed"],
        hcpcs_result["upserted"],
        hcpcs_result["detail"],
    )
    rebuild_fy2027_fts_index(conn)


def _evaluate_quality_gate(
    health_score: float,
    baseline_counts: Mapping[str, int],
    staging_counts: Mapping[str, int],
    min_health_score: float,
    max_row_drop_pct: float,
) -> list[str]:
    """Return human-readable failure reasons; empty list means quality gate passed."""
    reasons: list[str] = []
    if health_score < min_health_score:
        reasons.append(f"Health score {health_score:.2f} is below minimum {min_health_score:.2f}.")

    for table, base_count in sorted(baseline_counts.items()):
        if base_count <= 0:
            continue
        new_count = int(staging_counts.get(table, 0))
        drop_pct = ((base_count - new_count) / base_count) * 100.0
        if drop_pct > max_row_drop_pct:
            reasons.append(
                f"Table '{table}' dropped {drop_pct:.2f}% "
                f"({base_count} -> {new_count}, max allowed {max_row_drop_pct:.2f}%)."
            )
    return reasons


def run_atomic_sync(
    db_path: Path | str = DEFAULT_DB_PATH,
    output_dir: Path | str = DATA_DIR,
    min_health_score: float = 100.0,
    max_row_drop_pct: float = 5.0,
    force_download: bool = False,
    export_csvs: bool = True,
    specialty_prefixes: Sequence[str] | None = None,
    sync_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Build a staging SQLite DB, enforce quality gates, and atomically swap on pass."""
    started_at = _utc_now_iso()
    start_perf = time.perf_counter()

    db_file = Path(db_path)
    out_dir = Path(output_dir)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    staging_db_path = db_file.with_name(f"{db_file.name}.staging")
    backup_db_path = db_file.with_name(f"{db_file.name}.bak")
    live_health_report = db_file.parent / "health_report.json"
    staging_health_report = live_health_report.with_name(f"{live_health_report.name}.staging")
    metadata_path = db_file.parent / "sync_metadata.json"

    baseline_counts = _snapshot_table_counts(db_file)

    # Remove any stale staging artifacts from an interrupted previous run.
    staging_db_path.unlink(missing_ok=True)
    _remove_sqlite_sidecars(staging_db_path)
    staging_health_report.unlink(missing_ok=True)

    runner = sync_runner or default_sync_runner
    staging_conn: sqlite3.Connection | None = None
    report: dict[str, Any]
    try:
        logger.info("Building staging SQLite DB at %s", staging_db_path)
        staging_conn = get_connection(staging_db_path)
        init_db(staging_conn)
        _invoke_sync_runner(runner, staging_conn, force_download)
        indexed = rebuild_fy2027_fts_index(staging_conn)
        logger.info("Rebuilt staging FTS5 index (%d rows).", indexed)

        report = run_health_check(staging_conn, output_path=staging_health_report)
        _finalize_sqlite_connection(staging_conn)
        staging_conn = None
        _remove_sqlite_sidecars(staging_db_path)
    except Exception as exc:
        if staging_conn is not None:
            staging_conn.close()
        staging_db_path.unlink(missing_ok=True)
        _remove_sqlite_sidecars(staging_db_path)
        staging_health_report.unlink(missing_ok=True)

        finished_at = _utc_now_iso()
        duration_seconds = round(time.perf_counter() - start_perf, 3)
        metadata: dict[str, Any] = {
            "status": "aborted",
            "reason": f"Sync failed: {exc}",
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": duration_seconds,
            "health_score": 0.0,
            "table_counts": dict(baseline_counts),
            "row_deltas": {table: 0 for table in sorted(baseline_counts)},
            "backup_path": str(backup_db_path) if backup_db_path.exists() else None,
            "rollback_available": backup_db_path.exists(),
            "rolled_back": False,
        }
        _write_metadata_copies(metadata_path, out_dir, metadata)
        logger.error("Atomic sync aborted during staging build: %s", exc)
        return metadata

    staging_counts = {k: int(v) for k, v in report["table_counts"].items()}
    health_score = float(report["health_score"])
    row_deltas = _compute_row_deltas(baseline_counts, staging_counts)
    failure_reasons = _evaluate_quality_gate(
        health_score=health_score,
        baseline_counts=baseline_counts,
        staging_counts=staging_counts,
        min_health_score=min_health_score,
        max_row_drop_pct=max_row_drop_pct,
    )

    if failure_reasons:
        staging_db_path.unlink(missing_ok=True)
        _remove_sqlite_sidecars(staging_db_path)
        staging_health_report.unlink(missing_ok=True)

        reason = "; ".join(failure_reasons)
        finished_at = _utc_now_iso()
        duration_seconds = round(time.perf_counter() - start_perf, 3)
        metadata = {
            "status": "aborted",
            "reason": reason,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": duration_seconds,
            "health_score": health_score,
            "table_counts": staging_counts,
            "row_deltas": row_deltas,
            "backup_path": str(backup_db_path) if backup_db_path.exists() else None,
            "rollback_available": backup_db_path.exists(),
            "rolled_back": False,
        }
        _write_metadata_copies(metadata_path, out_dir, metadata)
        logger.error("Quality gate FAILED — live DB untouched: %s", reason)
        return metadata

    # Quality gate passed: back up existing live DB atomically, then swap staging into live.
    if db_file.exists():
        logger.info("Creating atomic backup copy at %s", backup_db_path)
        _atomic_copy_file(db_file, backup_db_path)

    os.replace(staging_db_path, db_file)
    _remove_sqlite_sidecars(db_file)
    os.replace(staging_health_report, live_health_report)

    out_health_report = out_dir / "health_report.json"
    if out_health_report.resolve() != live_health_report.resolve():
        _atomic_copy_file(live_health_report, out_health_report)

    if export_csvs:
        live_conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True)
        live_conn.row_factory = sqlite3.Row
        try:
            include_fy2027 = bool(
                staging_counts.get("icd10_fy2027_rules", 0) > 0
                or staging_counts.get("icd10_fy2027_changes", 0) > 0
            )
            exports = export_all_csvs(
                live_conn,
                output_dir=out_dir,
                include_fy2027=include_fy2027,
                specialty_prefixes=specialty_prefixes,
            )
            for name, (path, row_count) in exports.items():
                logger.info("Exported %s (%d rows) -> %s", name, row_count, path)
        finally:
            live_conn.close()

    finished_at = _utc_now_iso()
    duration_seconds = round(time.perf_counter() - start_perf, 3)
    rollback_available = backup_db_path.exists()
    metadata = {
        "status": "success",
        "reason": None,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration_seconds,
        "health_score": health_score,
        "table_counts": staging_counts,
        "row_deltas": row_deltas,
        "backup_path": str(backup_db_path) if rollback_available else None,
        "rollback_available": rollback_available,
        "rolled_back": False,
    }
    _write_metadata_copies(metadata_path, out_dir, metadata)
    logger.info(
        "Atomic sync SUCCEEDED in %.3fs (health_score=%.2f, rollback_available=%s).",
        duration_seconds,
        health_score,
        rollback_available,
    )
    return metadata


def rollback_database(
    db_path: Path | str = DEFAULT_DB_PATH,
    output_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically restore `<db_path>.bak` into `db_path` and refresh health & sync metadata."""
    started_at = _utc_now_iso()
    start_perf = time.perf_counter()

    db_file = Path(db_path)
    out_dir = Path(output_dir) if output_dir is not None else db_file.parent
    backup_db_path = db_file.with_name(f"{db_file.name}.bak")
    live_health_report = db_file.parent / "health_report.json"
    staging_health_report = live_health_report.with_name(f"{live_health_report.name}.staging")
    metadata_path = db_file.parent / "sync_metadata.json"

    _verify_sqlite_readable(backup_db_path)
    pre_rollback_counts = _snapshot_table_counts(db_file)

    logger.info("Rolling back %s from backup %s", db_file, backup_db_path)
    _atomic_copy_file(backup_db_path, db_file)
    _remove_sqlite_sidecars(db_file)

    staging_health_report.unlink(missing_ok=True)
    restored_conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True)
    restored_conn.row_factory = sqlite3.Row
    try:
        report = run_health_check(restored_conn, output_path=staging_health_report)
    finally:
        restored_conn.close()

    os.replace(staging_health_report, live_health_report)
    out_health_report = out_dir / "health_report.json"
    if out_health_report.resolve() != live_health_report.resolve():
        _atomic_copy_file(live_health_report, out_health_report)

    restored_counts = {k: int(v) for k, v in report["table_counts"].items()}
    row_deltas = _compute_row_deltas(pre_rollback_counts, restored_counts)
    finished_at = _utc_now_iso()
    duration_seconds = round(time.perf_counter() - start_perf, 3)

    metadata: dict[str, Any] = {
        "status": "rolled_back",
        "reason": f"Restored from backup {backup_db_path.name}",
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration_seconds,
        "health_score": float(report["health_score"]),
        "table_counts": restored_counts,
        "row_deltas": row_deltas,
        "backup_path": str(backup_db_path),
        "rollback_available": backup_db_path.exists(),
        "rolled_back": True,
    }
    _write_metadata_copies(metadata_path, out_dir, metadata)
    logger.info(
        "Database rollback COMPLETE in %.3fs (health_score=%.2f).",
        duration_seconds,
        metadata["health_score"],
    )
    return metadata
