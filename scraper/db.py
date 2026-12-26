"""SQLite storage, idempotent upserts, and UTF-8 CSV export utilities."""

from __future__ import annotations

import csv
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import (
    CROSSWALK_CSV_NAME,
    DATA_DIR,
    DEFAULT_DB_PATH,
    FY2027_CHANGES_CSV_NAME,
    FY2027_RULES_CSV_NAME,
    HCPCS_CSV_NAME,
    ICD10_CSV_NAME,
    SPECIALTY_PITCH_CSV_NAME,
    TERMINOLOGY_CSV_NAME,
)

_ALLOWED_TABLES = frozenset(
    {
        "icd10_diagnosis",
        "hcpcs_billing",
        "medical_terminology",
        "icd10_fy2027_rules",
        "icd10_fy2027_changes",
    }
)
_SAFE_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_ORDER_BY_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\s+COLLATE\s+NOCASE)?(?:\s+(?:ASC|DESC))?"
    r"(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*(?:\s+COLLATE\s+NOCASE)?(?:\s+(?:ASC|DESC))?)*$",
    re.IGNORECASE,
)
_CODE_SPLIT_RE = re.compile(r"[,;]+")
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def normalize_code_nodot(code: str) -> str:
    """Normalize an ICD-10-CM code to uppercase dotless form for indexed lookups."""
    return code.strip().upper().replace(".", "")


def _build_fts5_query(query: str) -> str:
    """Sanitize free-text input into a safe FTS5 prefix-match query string."""
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return ""
    return " ".join(f'"{tok}"*' for tok in tokens)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection and ensure its parent directory exists."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Initialize required tables idempotently."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS icd10_diagnosis (
            code TEXT PRIMARY KEY,
            description TEXT NOT NULL,
            category_prefix TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS hcpcs_billing (
            code TEXT PRIMARY KEY,
            description TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS medical_terminology (
            primary_name TEXT PRIMARY KEY,
            consumer_name TEXT,
            icd10_codes TEXT,
            synonyms TEXT,
            fetched_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS icd10_fy2027_rules (
            code TEXT PRIMARY KEY,
            code_nodot TEXT NOT NULL,
            is_billable INTEGER NOT NULL,
            short_description TEXT,
            long_description TEXT NOT NULL,
            chapter_desc TEXT,
            includes TEXT,
            inclusion_terms TEXT,
            excludes1 TEXT,
            excludes2 TEXT,
            code_first TEXT,
            use_additional_code TEXT,
            fetched_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS icd10_fy2027_changes (
            code TEXT NOT NULL,
            change_type TEXT NOT NULL,
            description TEXT,
            section_context TEXT,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (code, change_type)
        );

        CREATE INDEX IF NOT EXISTS idx_fy2027_rules_code_nodot
            ON icd10_fy2027_rules(code_nodot);

        CREATE INDEX IF NOT EXISTS idx_fy2027_rules_is_billable
            ON icd10_fy2027_rules(is_billable);

        CREATE INDEX IF NOT EXISTS idx_fy2027_changes_change_type
            ON icd10_fy2027_changes(change_type);

        CREATE VIRTUAL TABLE IF NOT EXISTS icd10_fy2027_fts USING fts5(
            code,
            short_description,
            long_description,
            inclusion_terms,
            tokenize='unicode61'
        );
        """
    )
    conn.commit()


def upsert_icd10_records(
    conn: sqlite3.Connection,
    records: Iterable[Mapping[str, str]],
) -> int:
    """Idempotently upsert ICD-10-CM diagnosis records."""
    rows = [
        (
            r["code"],
            r["description"],
            r["category_prefix"],
            r["fetched_at"],
        )
        for r in records
    ]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO icd10_diagnosis (code, description, category_prefix, fetched_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(code) DO UPDATE SET
            description = excluded.description,
            category_prefix = excluded.category_prefix,
            fetched_at = excluded.fetched_at
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def upsert_hcpcs_records(
    conn: sqlite3.Connection,
    records: Iterable[Mapping[str, str]],
) -> int:
    """Idempotently upsert HCPCS Level II billing records."""
    rows = [
        (
            r["code"],
            r["description"],
            r["fetched_at"],
        )
        for r in records
    ]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO hcpcs_billing (code, description, fetched_at)
        VALUES (?, ?, ?)
        ON CONFLICT(code) DO UPDATE SET
            description = excluded.description,
            fetched_at = excluded.fetched_at
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def upsert_terminology_records(
    conn: sqlite3.Connection,
    records: Iterable[Mapping[str, str]],
) -> int:
    """Idempotently upsert medical terminology and crosswalk records."""
    rows = [
        (
            r["primary_name"],
            r.get("consumer_name", ""),
            r.get("icd10_codes", ""),
            r.get("synonyms", ""),
            r["fetched_at"],
        )
        for r in records
    ]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO medical_terminology (
            primary_name, consumer_name, icd10_codes, synonyms, fetched_at
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(primary_name) DO UPDATE SET
            consumer_name = excluded.consumer_name,
            icd10_codes = excluded.icd10_codes,
            synonyms = excluded.synonyms,
            fetched_at = excluded.fetched_at
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def upsert_fy2027_rules(
    conn: sqlite3.Connection,
    records: Iterable[Mapping[str, Any]],
) -> int:
    """Idempotently upsert official CDC FY 2027 ICD-10-CM rules."""
    rows = [
        (
            r["code"],
            r["code_nodot"],
            int(r["is_billable"]),
            r.get("short_description", ""),
            r["long_description"],
            r.get("chapter_desc", ""),
            r.get("includes", ""),
            r.get("inclusion_terms", ""),
            r.get("excludes1", ""),
            r.get("excludes2", ""),
            r.get("code_first", ""),
            r.get("use_additional_code", ""),
            r["fetched_at"],
        )
        for r in records
    ]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO icd10_fy2027_rules (
            code, code_nodot, is_billable, short_description, long_description,
            chapter_desc, includes, inclusion_terms, excludes1, excludes2,
            code_first, use_additional_code, fetched_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code) DO UPDATE SET
            code_nodot = excluded.code_nodot,
            is_billable = excluded.is_billable,
            short_description = excluded.short_description,
            long_description = excluded.long_description,
            chapter_desc = excluded.chapter_desc,
            includes = excluded.includes,
            inclusion_terms = excluded.inclusion_terms,
            excludes1 = excluded.excludes1,
            excludes2 = excluded.excludes2,
            code_first = excluded.code_first,
            use_additional_code = excluded.use_additional_code,
            fetched_at = excluded.fetched_at
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def upsert_fy2027_changes(
    conn: sqlite3.Connection,
    records: Iterable[Mapping[str, str]],
) -> int:
    """Idempotently upsert CDC FY 2027 ICD-10-CM change records."""
    rows = [
        (
            r["code"],
            r["change_type"],
            r.get("description", ""),
            r.get("section_context", ""),
            r["fetched_at"],
        )
        for r in records
    ]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO icd10_fy2027_changes (
            code, change_type, description, section_context, fetched_at
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(code, change_type) DO UPDATE SET
            description = excluded.description,
            section_context = excluded.section_context,
            fetched_at = excluded.fetched_at
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def get_table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Return row counts for all pipeline tables."""
    counts: dict[str, int] = {}
    for table in (
        "icd10_diagnosis",
        "hcpcs_billing",
        "medical_terminology",
        "icd10_fy2027_rules",
        "icd10_fy2027_changes",
    ):
        if table not in _ALLOWED_TABLES:
            raise ValueError(f"Unsupported table name: {table!r}")
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()  # noqa: S608
        counts[table] = int(row["cnt"]) if row else 0
    return counts


def rebuild_fy2027_fts_index(conn: sqlite3.Connection) -> int:
    """Ensure indexes exist and rebuild the `icd10_fy2027_fts` FTS5 index."""
    init_db(conn)
    conn.execute("DELETE FROM icd10_fy2027_fts")
    conn.execute(
        """
        INSERT INTO icd10_fy2027_fts (
            code, short_description, long_description, inclusion_terms
        )
        SELECT
            code,
            COALESCE(short_description, ''),
            COALESCE(long_description, ''),
            COALESCE(inclusion_terms, '')
        FROM icd10_fy2027_rules
        """
    )
    conn.execute("INSERT INTO icd10_fy2027_fts(icd10_fy2027_fts) VALUES('optimize')")
    conn.commit()
    row = conn.execute("SELECT COUNT(*) AS cnt FROM icd10_fy2027_fts").fetchone()
    return int(row["cnt"]) if row else 0


def lookup_icd10_code(
    conn: sqlite3.Connection,
    code: str,
) -> dict[str, Any] | None:
    """Look up a dotted or dotless ICD-10-CM code (case-insensitive) with FY 2027 rules."""
    nodot = normalize_code_nodot(code)
    if not nodot:
        return None
    row = conn.execute(
        """
        SELECT code, code_nodot, is_billable, short_description, long_description,
               chapter_desc, includes, inclusion_terms, excludes1, excludes2,
               code_first, use_additional_code, fetched_at
        FROM icd10_fy2027_rules
        WHERE code_nodot = ?
        LIMIT 1
        """,
        (nodot,),
    ).fetchone()
    if row is None:
        return None

    changes = [
        {
            "code": c["code"],
            "change_type": c["change_type"],
            "description": c["description"] or "",
            "section_context": c["section_context"] or "",
        }
        for c in conn.execute(
            """
            SELECT code, change_type, description, section_context
            FROM icd10_fy2027_changes
            WHERE code = ?
            ORDER BY change_type ASC
            """,
            (row["code"],),
        ).fetchall()
    ]

    return {
        "valid": True,
        "code": row["code"],
        "code_nodot": row["code_nodot"],
        "is_billable": bool(row["is_billable"]),
        "short_description": row["short_description"] or "",
        "long_description": row["long_description"] or "",
        "chapter_desc": row["chapter_desc"] or "",
        "includes": row["includes"] or "",
        "inclusion_terms": row["inclusion_terms"] or "",
        "excludes1": row["excludes1"] or "",
        "excludes2": row["excludes2"] or "",
        "code_first": row["code_first"] or "",
        "use_additional_code": row["use_additional_code"] or "",
        "fy2027_changes": changes,
        "fetched_at": row["fetched_at"],
    }


def validate_icd10_batch(
    conn: sqlite3.Connection,
    codes: Sequence[str],
) -> list[dict[str, Any]]:
    """Validate a batch of ICD-10-CM codes in a single indexed SQL query."""
    normalized_inputs = [normalize_code_nodot(c) for c in codes]
    unique_nodots = sorted({n for n in normalized_inputs if n})

    found: dict[str, sqlite3.Row] = {}
    if unique_nodots:
        placeholders = ", ".join("?" for _ in unique_nodots)
        rows = conn.execute(
            "SELECT code, code_nodot, is_billable, long_description "  # noqa: S608
            "FROM icd10_fy2027_rules "
            f"WHERE code_nodot IN ({placeholders})",
            unique_nodots,
        ).fetchall()
        for row in rows:
            found[row["code_nodot"]] = row

    results: list[dict[str, Any]] = []
    for raw_code, nodot in zip(codes, normalized_inputs, strict=True):
        row = found.get(nodot) if nodot else None
        if row is None:
            results.append(
                {
                    "input_code": raw_code,
                    "normalized_code": nodot or None,
                    "valid": False,
                    "is_billable": False,
                    "warning": "Unknown ICD-10-CM code.",
                    "description": None,
                }
            )
            continue

        is_billable = bool(row["is_billable"])
        warning = (
            None
            if is_billable
            else "Non-billable header/category code; specify a more detailed billable subcode."
        )
        results.append(
            {
                "input_code": raw_code,
                "normalized_code": row["code"],
                "valid": True,
                "is_billable": is_billable,
                "warning": warning,
                "description": row["long_description"],
            }
        )
    return results


def search_icd10_fts(
    conn: sqlite3.Connection,
    query: str,
    billable_only: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> tuple[int, list[dict[str, Any]]]:
    """Search `icd10_fy2027_rules` via FTS5 with optional billable filtering."""
    fts_query = _build_fts5_query(query)
    if not fts_query:
        return 0, []

    where_extra = "AND r.is_billable = 1" if billable_only else ""
    total_row = conn.execute(
        "SELECT COUNT(*) AS cnt "  # noqa: S608
        "FROM icd10_fy2027_fts f "
        "JOIN icd10_fy2027_rules r ON r.code = f.code "
        f"WHERE icd10_fy2027_fts MATCH ? {where_extra}",
        (fts_query,),
    ).fetchone()
    total = int(total_row["cnt"]) if total_row else 0
    if total == 0:
        return 0, []

    rows = conn.execute(
        "SELECT "  # noqa: S608
        "r.code, r.code_nodot, r.is_billable, r.short_description, r.long_description, "
        "r.chapter_desc, r.inclusion_terms, r.excludes1, r.excludes2, "
        "bm25(icd10_fy2027_fts) AS rank "
        "FROM icd10_fy2027_fts "
        "JOIN icd10_fy2027_rules r ON r.code = icd10_fy2027_fts.code "
        f"WHERE icd10_fy2027_fts MATCH ? {where_extra} "
        "ORDER BY rank ASC, r.code ASC "
        "LIMIT ? OFFSET ?",
        (fts_query, limit, offset),
    ).fetchall()

    items = [
        {
            "code": row["code"],
            "code_nodot": row["code_nodot"],
            "is_billable": bool(row["is_billable"]),
            "short_description": row["short_description"] or "",
            "long_description": row["long_description"] or "",
            "chapter_desc": row["chapter_desc"] or "",
            "inclusion_terms": row["inclusion_terms"] or "",
            "excludes1": row["excludes1"] or "",
            "excludes2": row["excludes2"] or "",
        }
        for row in rows
    ]
    return total, items


def lookup_hcpcs_code(
    conn: sqlite3.Connection,
    code: str,
) -> dict[str, Any] | None:
    """Look up a single HCPCS Level II code (case-insensitive exact match)."""
    norm = code.strip().upper()
    if not norm:
        return None
    row = conn.execute(
        """
        SELECT code, description, fetched_at
        FROM hcpcs_billing
        WHERE UPPER(code) = ?
        LIMIT 1
        """,
        (norm,),
    ).fetchone()
    if row is None:
        return None
    return {
        "valid": True,
        "code": row["code"],
        "description": row["description"] or "",
        "fetched_at": row["fetched_at"],
    }


def search_hcpcs(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 20,
    offset: int = 0,
) -> tuple[int, list[dict[str, Any]]]:
    """Search `hcpcs_billing` by code prefix or description keyword."""
    cleaned = query.strip()
    if not cleaned:
        return 0, []
    pattern = f"%{cleaned}%"
    prefix_pattern = f"{cleaned.upper()}%"

    total_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM hcpcs_billing
        WHERE code LIKE ? COLLATE NOCASE
           OR description LIKE ? COLLATE NOCASE
        """,
        (pattern, pattern),
    ).fetchone()
    total = int(total_row["cnt"]) if total_row else 0
    if total == 0:
        return 0, []

    rows = conn.execute(
        """
        SELECT code, description, fetched_at
        FROM hcpcs_billing
        WHERE code LIKE ? COLLATE NOCASE
           OR description LIKE ? COLLATE NOCASE
        ORDER BY
            CASE
                WHEN UPPER(code) = UPPER(?) THEN 0
                WHEN UPPER(code) LIKE ? THEN 1
                ELSE 2
            END ASC,
            code ASC
        LIMIT ? OFFSET ?
        """,
        (pattern, pattern, cleaned, prefix_pattern, limit, offset),
    ).fetchall()

    items = [
        {
            "code": row["code"],
            "description": row["description"] or "",
            "fetched_at": row["fetched_at"],
        }
        for row in rows
    ]
    return total, items


def query_fy2027_changes(
    conn: sqlite3.Connection,
    change_type: str | None = None,
    prefix: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[int, list[dict[str, Any]]]:
    """Filter `icd10_fy2027_changes` by optional change_type and code prefix."""
    clauses: list[str] = []
    params: list[Any] = []

    if change_type:
        clauses.append("change_type = ?")
        params.append(change_type.strip().upper())

    if prefix:
        norm_prefix = normalize_code_nodot(prefix)
        if norm_prefix:
            clauses.append("REPLACE(UPPER(code), '.', '') LIKE ?")
            params.append(f"{norm_prefix}%")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    total_row = conn.execute(
        f"SELECT COUNT(*) AS cnt FROM icd10_fy2027_changes {where_sql}",  # noqa: S608
        params,
    ).fetchone()
    total = int(total_row["cnt"]) if total_row else 0
    if total == 0:
        return 0, []

    rows = conn.execute(
        "SELECT code, change_type, description, section_context "  # noqa: S608
        "FROM icd10_fy2027_changes "
        f"{where_sql} "
        "ORDER BY change_type ASC, code ASC "
        "LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()

    items = [
        {
            "code": row["code"],
            "change_type": row["change_type"],
            "description": row["description"] or "",
            "section_context": row["section_context"] or "",
        }
        for row in rows
    ]
    return total, items


def search_terminology(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search `medical_terminology` and enrich mapped ICD-10 codes with billable status."""
    cleaned = query.strip()
    if not cleaned:
        return []
    pattern = f"%{cleaned}%"

    term_rows = conn.execute(
        """
        SELECT primary_name, consumer_name, icd10_codes, synonyms
        FROM medical_terminology
        WHERE primary_name LIKE ? COLLATE NOCASE
           OR consumer_name LIKE ? COLLATE NOCASE
           OR synonyms LIKE ? COLLATE NOCASE
           OR icd10_codes LIKE ? COLLATE NOCASE
        ORDER BY primary_name COLLATE NOCASE ASC
        LIMIT ?
        """,
        (pattern, pattern, pattern, pattern, limit),
    ).fetchall()
    if not term_rows:
        return []

    all_nodots: set[str] = set()
    parsed_codes: list[list[str]] = []
    for row in term_rows:
        codes = [
            tok.strip() for tok in _CODE_SPLIT_RE.split(row["icd10_codes"] or "") if tok.strip()
        ]
        parsed_codes.append(codes)
        for c in codes:
            all_nodots.add(normalize_code_nodot(c))

    fy_lookup: dict[str, sqlite3.Row] = {}
    diag_lookup: dict[str, sqlite3.Row] = {}
    if all_nodots:
        nodot_list = sorted(all_nodots)
        placeholders = ", ".join("?" for _ in nodot_list)
        for r in conn.execute(
            "SELECT code, code_nodot, is_billable, long_description "  # noqa: S608
            "FROM icd10_fy2027_rules "
            f"WHERE code_nodot IN ({placeholders})",
            nodot_list,
        ).fetchall():
            fy_lookup[r["code_nodot"]] = r

        for r in conn.execute(
            "SELECT code, description "  # noqa: S608
            "FROM icd10_diagnosis "
            f"WHERE REPLACE(UPPER(code), '.', '') IN ({placeholders})",
            nodot_list,
        ).fetchall():
            diag_lookup[normalize_code_nodot(r["code"])] = r

    items: list[dict[str, Any]] = []
    for row, codes in zip(term_rows, parsed_codes, strict=True):
        mapped: list[dict[str, Any]] = []
        for raw_code in codes:
            nodot = normalize_code_nodot(raw_code)
            fy = fy_lookup.get(nodot)
            diag = diag_lookup.get(nodot)
            if fy is not None:
                mapped.append(
                    {
                        "code": fy["code"],
                        "is_billable": bool(fy["is_billable"]),
                        "official_description": fy["long_description"] or "",
                    }
                )
            elif diag is not None:
                mapped.append(
                    {
                        "code": diag["code"],
                        "is_billable": None,
                        "official_description": diag["description"] or "",
                    }
                )
            else:
                mapped.append(
                    {
                        "code": raw_code,
                        "is_billable": None,
                        "official_description": None,
                    }
                )

        items.append(
            {
                "primary_name": row["primary_name"],
                "consumer_name": row["consumer_name"] or "",
                "synonyms": row["synonyms"] or "",
                "mapped_icd10_codes": mapped,
            }
        )
    return items


def get_missing_terminology_icd10_codes(conn: sqlite3.Connection) -> list[str]:
    """Return ICD-10 codes referenced in `medical_terminology` missing from `icd10_diagnosis`."""
    existing = {
        (row["code"] or "").strip().upper()
        for row in conn.execute("SELECT code FROM icd10_diagnosis")
    }
    missing: dict[str, str] = {}
    for row in conn.execute("SELECT icd10_codes FROM medical_terminology"):
        raw = (row["icd10_codes"] or "").strip()
        if not raw:
            continue
        for token in _CODE_SPLIT_RE.split(raw):
            code = token.strip()
            if not code:
                continue
            key = code.upper()
            if key not in existing and key not in missing:
                missing[key] = code
    return [missing[k] for k in sorted(missing.keys())]


def backfill_icd10_from_fy2027(
    conn: sqlite3.Connection,
    codes: Sequence[str],
) -> int:
    """Backfill missing `icd10_diagnosis` rows from `icd10_fy2027_rules`."""
    if not codes:
        return 0
    upper_codes = sorted({c.strip().upper() for c in codes if c.strip()})
    if not upper_codes:
        return 0

    rows: list[sqlite3.Row] = []
    chunk_size = 500
    for start in range(0, len(upper_codes), chunk_size):
        chunk = upper_codes[start : start + chunk_size]
        placeholders = ", ".join("?" for _ in chunk)
        rows.extend(
            conn.execute(
                "SELECT code, long_description, fetched_at "  # noqa: S608
                "FROM icd10_fy2027_rules "
                f"WHERE UPPER(code) IN ({placeholders})",
                chunk,
            ).fetchall()
        )
    if not rows:
        return 0

    ts = _utc_now_iso()
    records = [
        {
            "code": row["code"],
            "description": row["long_description"],
            "category_prefix": row["code"].split(".", 1)[0],
            "fetched_at": row["fetched_at"] or ts,
        }
        for row in rows
    ]
    return upsert_icd10_records(conn, records)


def export_table_to_csv(
    conn: sqlite3.Connection,
    table_name: str,
    columns: Sequence[str],
    order_by: str,
    output_path: Path | str,
) -> int:
    """Export an allowlisted SQLite table to a UTF-8 CSV file."""
    if table_name not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported table name: {table_name!r}")
    for col in columns:
        if not _SAFE_SQL_IDENT_RE.fullmatch(col):
            raise ValueError(f"Unsupported column name: {col!r}")
    if not _SAFE_ORDER_BY_RE.fullmatch(order_by.strip()):
        raise ValueError(f"Unsupported order_by clause: {order_by!r}")

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    col_sql = ", ".join(columns)
    query = f"SELECT {col_sql} FROM {table_name} ORDER BY {order_by}"  # noqa: S608
    rows = conn.execute(query).fetchall()

    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([row[col] if row[col] is not None else "" for col in columns])

    return len(rows)


def export_crosswalk_csv(
    conn: sqlite3.Connection,
    output_path: Path | str,
) -> int:
    """Export terminology entries joined against ICD-10-CM and FY 2027 rule metadata."""
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    icd_lookup: dict[str, tuple[str, str]] = {}
    for row in conn.execute("SELECT code, description FROM icd10_diagnosis"):
        code = (row["code"] or "").strip()
        desc = (row["description"] or "").strip()
        if code:
            icd_lookup[code.upper()] = (code, desc)

    fy2027_lookup: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        """
        SELECT code, long_description, is_billable, excludes1, excludes2, use_additional_code
        FROM icd10_fy2027_rules
        """
    ):
        code = (row["code"] or "").strip()
        if code:
            fy2027_lookup[code.upper()] = {
                "code": code,
                "long_description": (row["long_description"] or "").strip(),
                "is_billable": row["is_billable"],
                "excludes1": (row["excludes1"] or "").strip(),
                "excludes2": (row["excludes2"] or "").strip(),
                "use_additional_code": (row["use_additional_code"] or "").strip(),
            }

    seen_pairs: set[tuple[str, str]] = set()
    output_rows: list[tuple[str, str, str, str, str, Any, str, str, str]] = []

    term_rows = conn.execute(
        """
        SELECT primary_name, consumer_name, icd10_codes, synonyms
        FROM medical_terminology
        """
    ).fetchall()

    for term in term_rows:
        primary_name = (term["primary_name"] or "").strip()
        consumer_name = (term["consumer_name"] or "").strip()
        synonyms = (term["synonyms"] or "").strip()
        raw_codes = (term["icd10_codes"] or "").strip()
        if not primary_name or not raw_codes:
            continue

        for token in _CODE_SPLIT_RE.split(raw_codes):
            candidate = token.strip()
            if not candidate:
                continue
            key = candidate.upper()
            fy_match = fy2027_lookup.get(key)
            icd_match = icd_lookup.get(key)
            if not fy_match and not icd_match:
                continue

            if fy_match:
                official_code = fy_match["code"]
                official_desc = fy_match["long_description"] or (icd_match[1] if icd_match else "")
                is_billable: Any = fy_match["is_billable"]
                excludes1 = fy_match["excludes1"]
                excludes2 = fy_match["excludes2"]
                use_additional = fy_match["use_additional_code"]
            else:
                official_code, official_desc = icd_match  # type: ignore[misc]
                is_billable = ""
                excludes1 = ""
                excludes2 = ""
                use_additional = ""

            pair_key = (primary_name, official_code)
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            output_rows.append(
                (
                    primary_name,
                    consumer_name,
                    official_code,
                    official_desc,
                    synonyms,
                    is_billable,
                    excludes1,
                    excludes2,
                    use_additional,
                )
            )

    output_rows.sort(key=lambda r: (r[0].lower(), r[2]))

    headers = [
        "primary_name",
        "consumer_name",
        "icd10_code",
        "official_icd10_description",
        "synonyms",
        "is_billable",
        "excludes1",
        "excludes2",
        "use_additional_code",
    ]
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        writer.writerows(output_rows)

    return len(output_rows)


def export_fy2027_rules_csv(
    conn: sqlite3.Connection,
    output_path: Path | str,
) -> int:
    """Export the full FY 2027 ICD-10-CM rules catalog to UTF-8 CSV."""
    return export_table_to_csv(
        conn,
        "icd10_fy2027_rules",
        [
            "code",
            "code_nodot",
            "is_billable",
            "short_description",
            "long_description",
            "chapter_desc",
            "includes",
            "inclusion_terms",
            "excludes1",
            "excludes2",
            "code_first",
            "use_additional_code",
            "fetched_at",
        ],
        "code ASC",
        output_path,
    )


def export_fy2027_changes_csv(
    conn: sqlite3.Connection,
    output_path: Path | str,
) -> int:
    """Export FY 2027 added, deleted, and revised codes to UTF-8 CSV."""
    return export_table_to_csv(
        conn,
        "icd10_fy2027_changes",
        ["code", "change_type", "description", "section_context", "fetched_at"],
        "change_type ASC, code ASC",
        output_path,
    )


def export_specialty_pitch_csv(
    conn: sqlite3.Connection,
    prefixes: Sequence[str],
    output_path: Path | str,
) -> int:
    """Export a focused client pitch CSV filtered by ICD-10-CM code prefixes."""
    clean_prefixes = sorted({p.strip().upper().replace(".", "") for p in prefixes if p.strip()})
    if not clean_prefixes:
        return 0

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    fy_count = conn.execute("SELECT COUNT(*) FROM icd10_fy2027_rules").fetchone()[0]
    if fy_count > 0:
        clauses = " OR ".join("UPPER(code_nodot) LIKE ?" for _ in clean_prefixes)
        params = [f"{p}%" for p in clean_prefixes]
        columns = [
            "code",
            "code_nodot",
            "is_billable",
            "short_description",
            "long_description",
            "chapter_desc",
            "includes",
            "inclusion_terms",
            "excludes1",
            "excludes2",
            "code_first",
            "use_additional_code",
            "fetched_at",
        ]
        rows = conn.execute(
            f"SELECT {', '.join(columns)} FROM icd10_fy2027_rules "  # noqa: S608
            f"WHERE {clauses} ORDER BY code ASC",
            params,
        ).fetchall()
    else:
        clauses = " OR ".join("REPLACE(UPPER(code), '.', '') LIKE ?" for _ in clean_prefixes)
        params = [f"{p}%" for p in clean_prefixes]
        columns = ["code", "description", "category_prefix", "fetched_at"]
        rows = conn.execute(
            f"SELECT {', '.join(columns)} FROM icd10_diagnosis WHERE {clauses} ORDER BY code ASC",  # noqa: S608
            params,
        ).fetchall()

    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([row[col] if row[col] is not None else "" for col in columns])

    return len(rows)


def export_all_csvs(
    conn: sqlite3.Connection,
    output_dir: Path | str = DATA_DIR,
    include_fy2027: bool = False,
    specialty_prefixes: Sequence[str] | None = None,
) -> dict[str, tuple[Path, int]]:
    """Export pipeline CSV files into `output_dir`."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    exports: dict[str, tuple[Path, int]] = {}

    icd_path = out_dir / ICD10_CSV_NAME
    exports["icd10_diagnosis"] = (
        icd_path,
        export_table_to_csv(
            conn,
            "icd10_diagnosis",
            ["code", "description", "category_prefix", "fetched_at"],
            "code ASC",
            icd_path,
        ),
    )

    hcpcs_path = out_dir / HCPCS_CSV_NAME
    exports["hcpcs_billing"] = (
        hcpcs_path,
        export_table_to_csv(
            conn,
            "hcpcs_billing",
            ["code", "description", "fetched_at"],
            "code ASC",
            hcpcs_path,
        ),
    )

    term_path = out_dir / TERMINOLOGY_CSV_NAME
    exports["medical_terminology"] = (
        term_path,
        export_table_to_csv(
            conn,
            "medical_terminology",
            ["primary_name", "consumer_name", "icd10_codes", "synonyms", "fetched_at"],
            "primary_name COLLATE NOCASE ASC",
            term_path,
        ),
    )

    crosswalk_path = out_dir / CROSSWALK_CSV_NAME
    exports["client_sample_crosswalk"] = (
        crosswalk_path,
        export_crosswalk_csv(conn, crosswalk_path),
    )

    if include_fy2027:
        rules_path = out_dir / FY2027_RULES_CSV_NAME
        exports["fy2027_icd10_full_rules"] = (
            rules_path,
            export_fy2027_rules_csv(conn, rules_path),
        )

        changes_path = out_dir / FY2027_CHANGES_CSV_NAME
        exports["fy2027_changes_summary"] = (
            changes_path,
            export_fy2027_changes_csv(conn, changes_path),
        )

    if specialty_prefixes:
        pitch_path = out_dir / SPECIALTY_PITCH_CSV_NAME
        exports["client_specialty_pitch"] = (
            pitch_path,
            export_specialty_pitch_csv(conn, specialty_prefixes, pitch_path),
        )

    return exports
